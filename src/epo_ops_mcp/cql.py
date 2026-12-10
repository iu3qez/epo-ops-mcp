"""CQL construction for the four search tools.

Every tool reduces to "an OR-list of values on one index, plus fixed clauses":

    (ic=C14C or ic=C14B) and pd within "20261001 20261130" and pn=CN
    txt=leather and (ic=C09D or ic=D06N) and pd within "..." and pn=CN
    (pa="陕西科技大学" or pa="兴业皮革科技股份有限公司") and pd within "..." and pn=CN

The OR-list is split into chunks of at most `max_terms` terms, fixed clauses
included. The guide documents no term limit, and the ~20 reported on the EPO
forum does not hold: the live probe (2026-12-09, scripts/probe.py) had 201
single-token terms and 60 quoted names (CJK, or five Latin words each)
accepted, with the last OR term still honoured. Chunking stays as a guard
against oversized queries (413 still splits the list), with a default of 50.
The date window is *not* baked in: the collector bisects it, so a `QuerySpec`
renders CQL for any window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

# IPC: subclass (C14C), main group (C14C3, C14C3/00) or subgroup (D06N3/14).
# Spaces are tolerated on input.
_IPC_RE = re.compile(r"^[A-H]\d{2}[A-Z](\d{1,4}(/\d{1,6})?)?$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_BARE_WORD_RE = re.compile(r"^[A-Za-z0-9]+$")
_CQL_KEYWORDS = {"and", "or", "not", "prox", "within", "any", "all"}

DATE_FIELD = "pd"
COUNTRY_FIELD = "pn"
IPC_FIELD = "ic"
TEXT_FIELD = "txt"
APPLICANT_FIELD = "pa"
INVENTOR_FIELD = "in"


class QueryError(ValueError):
    """Invalid tool input: reported to the caller as `invalid_query`, never sent to OPS."""


# --- values ------------------------------------------------------------------


def quote(value: str) -> str:
    """Double-quote a CQL term, escaping backslashes and quotes."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def term(value: str) -> str:
    """A bare word stays bare (`leather`, `C14C`); anything else is quoted."""
    if _BARE_WORD_RE.match(value) and value.lower() not in _CQL_KEYWORDS:
        return value
    return quote(value)


def term_cost(value: str) -> int:
    """Terms a value counts for. A quoted name or phrase is one (probe check 3)."""
    return 1


def normalize_ipc(code: str) -> str:
    """Compact, upper-case IPC code; a main group "X/00" becomes "X".

    OPS treats `ic=C14C3/00` as that literal code (404 when no document carries
    it), while `ic=C14C3` covers 3/00 and every subgroup 3/xx (probe check 2).
    """
    compact = re.sub(r"\s+", "", code or "").upper()
    if not _IPC_RE.match(compact):
        raise QueryError(
            f"invalid IPC code {code!r} (expected e.g. C14C, C14C3, D06N3/00 or C14C3/16)"
        )
    return compact.removesuffix("/00")


def normalize_country(country: str | None) -> str | None:
    if country is None or not country.strip():
        return None
    value = country.strip().upper()
    if not _COUNTRY_RE.match(value):
        raise QueryError(f"invalid country code {country!r} (expected two letters, e.g. CN)")
    return value


def clean_names(names: list[str]) -> list[str]:
    """Trim, collapse inner whitespace, drop blanks and duplicates (order kept)."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in names or []:
        name = " ".join((raw or "").split())
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    if not out:
        raise QueryError("at least one non-empty name is required")
    return out


def clean_ipcs(codes: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes or []:
        norm = normalize_ipc(code)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def parse_date(value: str | date, field: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        raise QueryError(f"{field} must be an ISO date YYYY-MM-DD, got {value!r}") from None


def date_window(date_from: str | date, date_to: str | date) -> tuple[date, date]:
    start = parse_date(date_from, "date_from")
    end = parse_date(date_to, "date_to")
    if start > end:
        raise QueryError(f"date_from {start} is after date_to {end}")
    return start, end


def window_clause(start: date, end: date) -> str:
    """`pd within` is inclusive at both ends (guide §4.2)."""
    return f'{DATE_FIELD} within "{start:%Y%m%d} {end:%Y%m%d}"'


def or_group(index: str, values: list[str] | tuple[str, ...]) -> str:
    parts = [f"{index}={term(v)}" for v in values]
    return parts[0] if len(parts) == 1 else "(" + " or ".join(parts) + ")"


# --- query specs -------------------------------------------------------------


@dataclass(frozen=True)
class QuerySpec:
    """One OPS query without its date window.

    `values` are the OR-chunk values this query covers (names or IPC codes),
    `chunk` its position among the chunks of the same tool call.
    """

    prefix: str  # e.g. 'txt=leather' or '' (ANDed before the OR group)
    index: str  # the OR-list index: ic / pa / in
    values: tuple[str, ...]
    country: str | None
    chunk: int = 0

    def cql(self, start: date, end: date) -> str:
        parts = [self.prefix] if self.prefix else []
        if self.values:
            parts.append(or_group(self.index, self.values))
        parts.append(window_clause(start, end))
        if self.country:
            parts.append(f"{COUNTRY_FIELD}={self.country}")
        return " and ".join(parts)


def _chunks(values: list[str], budget: int) -> list[tuple[str, ...]]:
    if budget < 1:
        raise QueryError("query too long: fixed clauses leave no room for the OR list")
    chunks: list[tuple[str, ...]] = []
    current: list[str] = []
    used = 0
    for value in values:
        cost = term_cost(value)
        if current and used + cost > budget:
            chunks.append(tuple(current))
            current, used = [], 0
        current.append(value)
        used += cost
    if current:
        chunks.append(tuple(current))
    return chunks


def _fixed_terms(country: str | None, prefix_terms: int = 0) -> int:
    return 1 + (1 if country else 0) + prefix_terms  # pd within + pn= + prefix


def _specs(
    prefix: str,
    index: str,
    values: list[str],
    country: str | None,
    max_terms: int,
    prefix_terms: int = 0,
) -> list[QuerySpec]:
    budget = max_terms - _fixed_terms(country, prefix_terms)
    return [
        QuerySpec(prefix, index, chunk, country, i)
        for i, chunk in enumerate(_chunks(values, budget))
    ]


def ipc_specs(ipc: list[str], *, country: str | None, max_terms: int) -> list[QuerySpec]:
    codes = clean_ipcs(ipc)
    if not codes:
        raise QueryError("at least one IPC code is required")
    return _specs("", IPC_FIELD, codes, normalize_country(country), max_terms)


def fulltext_specs(
    text: str, ipc: list[str] | None, *, country: str | None, max_terms: int
) -> list[QuerySpec]:
    words = " ".join((text or "").split())
    if not words:
        raise QueryError("text is required")
    prefix = f"{TEXT_FIELD}={term(words)}"
    country = normalize_country(country)
    codes = clean_ipcs(ipc or [])
    if not codes:
        # No OR-list: a single query whose "values" are empty.
        if _fixed_terms(country, term_cost(words)) > max_terms:
            raise QueryError("query too long")
        return [QuerySpec(prefix, IPC_FIELD, (), country, 0)]
    return _specs(prefix, IPC_FIELD, codes, country, max_terms, term_cost(words))


def name_specs(
    field: str, names: list[str], *, country: str | None, max_terms: int
) -> list[QuerySpec]:
    if field not in (APPLICANT_FIELD, INVENTOR_FIELD):
        raise ValueError(f"unsupported name field {field!r}")
    return _specs("", field, clean_names(names), normalize_country(country), max_terms)


def split_spec(spec: QuerySpec) -> list[QuerySpec]:
    """Halve a chunk's OR-list after a 413 from OPS. A single value cannot be split."""
    if len(spec.values) < 2:
        raise QueryError(f"OPS rejected the query as too large even for one value: {spec.values}")
    mid = len(spec.values) // 2
    return [
        QuerySpec(spec.prefix, spec.index, spec.values[:mid], spec.country, spec.chunk),
        QuerySpec(spec.prefix, spec.index, spec.values[mid:], spec.country, spec.chunk),
    ]
