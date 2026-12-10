"""OPS BadgerFish JSON -> flat records (PRD §9).

OPS JSON follows the BadgerFish convention: attributes are `@name`, text is
`$`, and a repeated element becomes a list only when it repeats; a single one
is a bare object. `as_list()` is applied to every element that *can* repeat.

Path of a search result:
    ops:world-patent-data / ops:biblio-search (@total-result-count)
      / ops:search-result / exchange-documents[] / exchange-document
`abstract` is a sibling of `bibliographic-data`, not a child.

Rules (PRD §9): missing fields are `null`, never "" and never omitted; dates
are ISO; IPC is compact (`D06N3/00`); the publication number is
country + doc-number + kind exactly as OPS gives them (no invented padding).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

# OPS tags the original-language text "ol"; for the offices we care about the
# language is implied by the country.
_OL_LANG_BY_COUNTRY = {"CN": "zh", "TW": "zh", "HK": "zh", "JP": "ja", "KR": "ko"}

# CN numbering: first digit 1 = invention, 2 = utility model, 3 = design.
_CN_KIND_BY_DIGIT = {"1": "A", "2": "U", "3": "S"}
_CN_KIND_FAMILY = {"A": "A", "B": "A", "C": "A", "U": "U", "Y": "U", "S": "S", "D": "S"}

_IPC_TEXT_RE = re.compile(r"^\s*([A-H])\s*(\d{2})\s*([A-Z])\s*(\d{1,4})\s*/\s*(\d{1,6})")
# Only the inline markup OPS is known to leave in titles; a bare "<" (e.g. "<100 nm") stays.
_TAG_RE = re.compile(r"</?(?:b|i|u|sub|sup|br)\b[^>]*>", re.I)


# --- BadgerFish helpers -----------------------------------------------------------


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def text(value: Any) -> str | None:
    """Text of a BadgerFish node: `$`, or the concatenation of nested `$`/`p` parts."""
    if value is None:
        return None
    if isinstance(value, str):
        result = value
    elif isinstance(value, list):
        parts = [text(v) for v in value]
        result = "\n".join(p for p in parts if p)
    elif isinstance(value, dict):
        if "$" in value:
            result = str(value["$"])
        elif "p" in value:
            result = text(value["p"]) or ""
        else:
            return None
    else:
        result = str(value)
    result = _TAG_RE.sub("", result).strip()
    return result or None


def iso_date(value: str | None) -> str | None:
    if not value:
        return None
    digits = value.strip()
    if len(digits) != 8 or not digits.isdigit():
        return None
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def parse_ipc_text(raw: str | None) -> str | None:
    """Fixed-width `classification-ipcr` text -> compact code.

    "D06N   3/   00   A I" -> "D06N3/00"; "H01M  10/  0525  A I" -> "H01M10/0525".
    """
    if not raw:
        return None
    m = _IPC_TEXT_RE.match(raw)
    if not m:
        return None
    section, cls, subclass, group, subgroup = m.groups()
    return f"{section}{cls}{subclass}{int(group)}/{subgroup}"


def ipc_matches(code: str, query_code: str) -> bool:
    """Does a record's IPC fall under a query code?

    Subclass `C14C` covers everything in it; main group `C14C3` covers 3/00 and
    3/xx but not 13/xx or 31/xx; a subgroup matches only itself.
    """
    if "/" in query_code:
        return code == query_code
    if len(query_code) == 4:
        return code.startswith(query_code)
    return code.split("/", 1)[0] == query_code


# --- record ----------------------------------------------------------------------


@dataclass
class Record:
    publication_number: str | None
    country: str | None
    kind: str | None
    kind_from_number: str | None
    publication_date: str | None
    application_number: str | None
    application_date: str | None
    family_id: str | None
    title: str | None
    title_lang: str | None
    title_en: str | None
    abstract: str | None
    abstract_lang: str | None
    abstract_en: str | None
    applicants: list[str]
    inventors: list[str]
    ipc: list[str]
    ipc_main: str | None
    # Every name variant (original + epodoc), for name matching; not serialized.
    applicant_names_all: list[str] = field(default_factory=list, repr=False)
    inventor_names_all: list[str] = field(default_factory=list, repr=False)

    def to_dict(self, *, include_abstract: bool) -> dict[str, Any]:
        data = asdict(self)
        data.pop("applicant_names_all")
        data.pop("inventor_names_all")
        if not include_abstract:
            data["abstract"] = data["abstract_lang"] = data["abstract_en"] = None
        return data

    @property
    def kind_conflict(self) -> bool:
        if not self.kind or not self.kind_from_number:
            return False
        return _CN_KIND_FAMILY.get(self.kind[0]) != self.kind_from_number


@dataclass
class SearchResult:
    total: int
    records: list[Record]
    warnings: list[str]


def _lang(lang: str | None, country: str | None) -> str | None:
    if lang == "ol":
        return _OL_LANG_BY_COUNTRY.get(country or "", "ol")
    return lang


def _pick_language(
    nodes: list[Any], country: str | None
) -> tuple[str | None, str | None, str | None]:
    """(text, lang, english) from multilingual nodes.

    The main text is the original-language one (`ol`); failing that the first
    non-English one; failing that English. `english` is filled only when the
    main text is not already English (PRD §9: en goes in its own field).
    """
    by_lang: dict[str, str] = {}
    order: list[str] = []
    for node in nodes:
        lang = (node.get("@lang") if isinstance(node, dict) else None) or "ol"
        value = text(node)
        if value and lang not in by_lang:
            by_lang[lang] = value
            order.append(lang)
    if not order:
        return None, None, None
    main = "ol" if "ol" in by_lang else next((lang for lang in order if lang != "en"), "en")
    english = by_lang.get("en") if main != "en" else None
    return by_lang[main], _lang(main, country), english


_PARA_NUMBER_RE = re.compile(r"(?m)^\s*\[\d{4}\]\s*")


def _strip_para_numbers(value: str | None) -> str | None:
    """CN abstracts start with a paragraph number ("[0001]    本发明…"); drop it."""
    if not value:
        return value
    return _PARA_NUMBER_RE.sub("", value).strip() or None


def _docdb_id(reference: Any) -> dict[str, Any]:
    for doc_id in as_list((reference or {}).get("document-id")):
        if isinstance(doc_id, dict) and doc_id.get("@document-id-type") == "docdb":
            return doc_id
    ids = as_list((reference or {}).get("document-id"))
    return ids[0] if ids and isinstance(ids[0], dict) else {}


def _party_names(parties: Any, group: str, item: str, name_key: str) -> tuple[list[str], list[str]]:
    """(preferred names, all names). Preferred = `original` format, else `epodoc`."""
    by_format: dict[str, list[tuple[int, str]]] = {}
    for party in as_list(((parties or {}).get(group) or {}).get(item)):
        if not isinstance(party, dict):
            continue
        name = text((party.get(name_key) or {}).get("name"))
        if not name:
            continue
        try:
            seq = int(party.get("@sequence", 0))
        except (TypeError, ValueError):
            seq = 0
        by_format.setdefault(party.get("@data-format") or "unknown", []).append((seq, name))

    def ordered(fmt: str) -> list[str]:
        seen: set[str] = set()
        out = []
        for _, name in sorted(by_format.get(fmt, []), key=lambda x: x[0]):
            if name not in seen:
                seen.add(name)
                out.append(name)
        return out

    for fmt in ("original", "epodoc", "docdb", "unknown"):
        preferred = ordered(fmt)
        if preferred:
            break
    else:
        preferred = []
    all_names: list[str] = []
    for fmt in by_format:
        for name in ordered(fmt):
            if name not in all_names:
                all_names.append(name)
    return preferred, all_names


def _ipc(biblio: dict[str, Any]) -> tuple[list[str], str | None]:
    entries: list[tuple[int, str]] = []
    for item in as_list((biblio.get("classifications-ipcr") or {}).get("classification-ipcr")):
        if not isinstance(item, dict):
            continue
        code = parse_ipc_text(text(item.get("text")))
        if not code:
            continue
        try:
            seq = int(item.get("@sequence", 0))
        except (TypeError, ValueError):
            seq = 0
        entries.append((seq, code))
    entries.sort(key=lambda x: x[0])
    codes: list[str] = []
    for _, code in entries:
        if code not in codes:
            codes.append(code)
    # The search response carries no main/secondary flag: the fixed-width text ends in
    # "A I" only (probe check 5). ipc_main is the first listed (sequence 1), which is
    # the order the office published. A hit on a later code means a secondary class.
    return codes, (codes[0] if codes else None)


def kind_from_number(country: str | None, doc_number: str | None) -> str | None:
    if country != "CN" or not doc_number or len(doc_number) < 9:
        return None
    return _CN_KIND_BY_DIGIT.get(doc_number[0])


def normalize_document(doc: dict[str, Any]) -> Record:
    """One `exchange-document` object -> Record."""
    biblio = doc.get("bibliographic-data") or {}
    pub = _docdb_id(biblio.get("publication-reference"))
    country = doc.get("@country") or text(pub.get("country"))
    number = doc.get("@doc-number") or text(pub.get("doc-number"))
    kind = doc.get("@kind") or text(pub.get("kind"))
    pub_number = f"{country}{number}{kind or ''}" if country and number else None

    app = _docdb_id(biblio.get("application-reference"))
    title, title_lang, title_en = _pick_language(as_list(biblio.get("invention-title")), country)
    abstract, abstract_lang, abstract_en = _pick_language(as_list(doc.get("abstract")), country)
    abstract, abstract_en = _strip_para_numbers(abstract), _strip_para_numbers(abstract_en)
    parties = biblio.get("parties")
    applicants, applicants_all = _party_names(parties, "applicants", "applicant", "applicant-name")
    inventors, inventors_all = _party_names(parties, "inventors", "inventor", "inventor-name")
    ipc, ipc_main = _ipc(biblio)

    return Record(
        publication_number=pub_number,
        country=country,
        kind=kind,
        kind_from_number=kind_from_number(country, number),
        publication_date=iso_date(text(pub.get("date"))),
        application_number=text(app.get("doc-number")),
        application_date=iso_date(text(app.get("date"))),
        family_id=doc.get("@family-id"),
        title=title,
        title_lang=title_lang,
        title_en=title_en,
        abstract=abstract,
        abstract_lang=abstract_lang,
        abstract_en=abstract_en,
        applicants=applicants,
        inventors=inventors,
        ipc=ipc,
        ipc_main=ipc_main,
        applicant_names_all=applicants_all,
        inventor_names_all=inventors_all,
    )


def parse_search(data: dict[str, Any] | None) -> SearchResult:
    """A whole `search/biblio` response -> total count, records and warnings."""
    if data is None:  # 404 EntityNotFound: no results
        return SearchResult(0, [], [])
    search = (data.get("ops:world-patent-data") or {}).get("ops:biblio-search") or {}
    try:
        total = int(search.get("@total-result-count", 0))
    except (TypeError, ValueError):
        total = 0
    records: list[Record] = []
    warnings: list[str] = []
    result = search.get("ops:search-result") or {}
    for entry in as_list(result.get("exchange-documents")):
        doc = entry.get("exchange-document") if isinstance(entry, dict) else None
        for one in as_list(doc):
            if not isinstance(one, dict):
                continue
            record = normalize_document(one)
            records.append(record)
            if record.kind_conflict:
                warnings.append(
                    f"{record.publication_number}: kind {record.kind} but the number "
                    f"suggests {record.kind_from_number}; both kept"
                )
    return SearchResult(total, records, warnings)


# --- filters and matching ----------------------------------------------------------


def kind_matches(kind: str | None, wanted: list[str]) -> bool:
    """`A` keeps A, A1, A2...; `A1` keeps only A1. No kind -> never matches."""
    if not kind:
        return False
    return any(kind == w or (len(w) == 1 and kind.startswith(w)) for w in wanted)


def _fold(name: str) -> str:
    # Full-width space (U+3000) and other whitespace collapse; case-insensitive for Latin.
    return " ".join(name.replace("　", " ").split()).casefold()


def match_names(record_names: list[str], query_names: list[str]) -> dict[str, str]:
    """{query name: "exact" | "contains"} for every query name the record carries.

    Matching is against every name variant on the record. Nothing is discarded
    here (brainstorm D3): an empty dict means OPS matched the record on a form
    we cannot see, and the collector decides how to report it.
    """
    folded = [_fold(n) for n in record_names]
    result: dict[str, str] = {}
    for query in query_names:
        q = _fold(query)
        if not q:
            continue
        if any(q == n for n in folded):
            result[query] = "exact"
        elif any(q in n for n in folded):
            result[query] = "contains"
    return result
