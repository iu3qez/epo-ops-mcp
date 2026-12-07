"""Collection state machine: OR-chunks -> date windows -> bisection -> pages.

One `Collector.run()` call is one tool call. It works through the search until
it is complete or a budget runs out (time: `ops_call_budget_s`; size:
`ops_page_max_chars`), then returns the records gathered so far plus a signed
cursor holding the exact position (plan §4, brainstorm D1):

    chunks[ci]        current OR-chunk (names or IPC codes)
    win               queue of [from, to] date windows still to visit (front first)
    off               1-based OPS offset of the next page in win[0]
    skip              records of that page already processed (emitted or dropped)
    counted           win[0]'s hit count is already in the totals

Windows over `ops_bisect_threshold` hits are halved into *non-overlapping*
halves ([a, mid], [mid+1, b]; `pd within` is inclusive), down to one day.

Dedup across chunks is stateless: a record met in chunk k is dropped when it
carries, exactly, a name (or an IPC code) of an earlier chunk, because that
chunk's query has already returned it. "Contains" matches are not trusted for
this: the worst case is a duplicate, never a lost record.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from epo_ops_mcp.cache import TTLCache
from epo_ops_mcp.client import BudgetExhausted, OpsClient
from epo_ops_mcp.config import Settings
from epo_ops_mcp.cql import (
    APPLICANT_FIELD,
    INVENTOR_FIELD,
    IPC_FIELD,
    TEXT_FIELD,
    QueryError,
    QuerySpec,
    date_window,
    fulltext_specs,
    ipc_specs,
    name_specs,
    normalize_country,
    term,
)
from epo_ops_mcp.cursor import CursorCodec, CursorError
from epo_ops_mcp.errors import ErrorCode, OpsError
from epo_ops_mcp.logs import log_event
from epo_ops_mcp.normalize import Record, SearchResult, ipc_matches, kind_matches, match_names
from epo_ops_mcp.normalize import parse_search as _parse_search

log = logging.getLogger(__name__)

OPS_MAX_POSITION = 2000  # OPS serves at most the first 2000 results of a query
MAX_WARNINGS = 50
ENVELOPE_RESERVE_CHARS = 1500  # room for the envelope's own fields
_KIND_RE = re.compile(r"^[A-Z][0-9]?$")

TOOLS = ("ipc", "fulltext", "applicant", "inventor")
_NAME_FIELD = {"applicant": APPLICANT_FIELD, "inventor": INVENTOR_FIELD}


# --- parameters ------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchParams:
    """Validated, normalized parameters of one search (stored inside the cursor)."""

    tool: str
    date_from: str
    date_to: str
    country: str | None = "CN"
    kind: tuple[str, ...] = ("A",)
    max_results: int = 2000
    include_abstract: bool = False
    ipc: tuple[str, ...] = ()
    text: str | None = None
    names: tuple[str, ...] = ()

    @classmethod
    def create(
        cls,
        tool: str,
        *,
        date_from: str,
        date_to: str,
        country: str | None = "CN",
        kind: list[str] | tuple[str, ...] | None = ("A",),
        max_results: int = 2000,
        include_abstract: bool = False,
        ipc: list[str] | tuple[str, ...] | None = None,
        text: str | None = None,
        names: list[str] | tuple[str, ...] | None = None,
        max_terms: int = 20,
    ) -> SearchParams:
        if tool not in TOOLS:
            raise ValueError(f"unknown tool {tool!r}")
        start, end = date_window(date_from, date_to)
        kinds = tuple(dict.fromkeys(k.strip().upper() for k in (kind or ()) if k and k.strip()))
        if not kinds:
            raise QueryError("kind must list at least one kind code, e.g. ['A']")
        for k in kinds:
            if not _KIND_RE.match(k):
                raise QueryError(f"invalid kind {k!r} (expected e.g. A, U, S, B1)")
        if not 1 <= int(max_results) <= 100_000:
            raise QueryError("max_results must be between 1 and 100000")
        params = cls(
            tool=tool,
            date_from=start.isoformat(),
            date_to=end.isoformat(),
            country=normalize_country(country),
            kind=kinds,
            max_results=int(max_results),
            include_abstract=bool(include_abstract),
            ipc=tuple(ipc or ()),
            text=" ".join(text.split()) if text else None,
            names=tuple(names or ()),
        )
        # Building the chunks validates IPC codes / names / text and normalizes them.
        chunks = params.initial_chunks(max_terms)
        flat = tuple(v for chunk in chunks for v in chunk)
        if tool in _NAME_FIELD:
            return _replace(params, names=flat)
        return _replace(params, ipc=flat)

    def initial_chunks(self, max_terms: int) -> list[list[str]]:
        if self.tool == "ipc":
            specs = ipc_specs(list(self.ipc), country=self.country, max_terms=max_terms)
        elif self.tool == "fulltext":
            specs = fulltext_specs(
                self.text or "", list(self.ipc), country=self.country, max_terms=max_terms
            )
        else:
            specs = name_specs(
                _NAME_FIELD[self.tool], list(self.names), country=self.country,
                max_terms=max_terms,
            )  # fmt: skip
        return [list(s.values) for s in specs]

    def spec(self, values: list[str], chunk: int) -> QuerySpec:
        if self.tool in _NAME_FIELD:
            return QuerySpec("", _NAME_FIELD[self.tool], tuple(values), self.country, chunk)
        prefix = f"{TEXT_FIELD}={term(self.text or '')}" if self.tool == "fulltext" else ""
        return QuerySpec(prefix, IPC_FIELD, tuple(values), self.country, chunk)

    @property
    def is_name_search(self) -> bool:
        return self.tool in _NAME_FIELD

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = list(self.kind)
        data["ipc"] = list(self.ipc)
        data["names"] = list(self.names)
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> SearchParams:
        try:
            return cls(
                tool=data["tool"],
                date_from=data["date_from"],
                date_to=data["date_to"],
                country=data["country"],
                kind=tuple(data["kind"]),
                max_results=int(data["max_results"]),
                include_abstract=bool(data["include_abstract"]),
                ipc=tuple(data["ipc"]),
                text=data["text"],
                names=tuple(data["names"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CursorError("cursor carries invalid parameters") from exc


def _replace(params: SearchParams, **changes: Any) -> SearchParams:
    return SearchParams(**{**asdict(params), **changes})


# --- page source -----------------------------------------------------------------------


@dataclass(frozen=True)
class Page:
    result: SearchResult
    begin: int
    end: int  # actually served (a 503 may have halved the request)
    cached: bool


class PageSource:
    """OPS pages through the client, memoised in the TTL cache."""

    def __init__(self, client: OpsClient, cache: TTLCache | None = None) -> None:
        self.client = client
        self.cache = cache

    def has(self, cql: str, begin: int, end: int) -> bool:
        return self.cache is not None and (cql, begin, end) in self.cache

    async def fetch(self, cql: str, begin: int, end: int, deadline: float | None) -> Page:
        key = (cql, begin, end)
        if self.cache is not None:
            hit = self.cache.get(key)
            if hit is not None:
                result, served_end = hit
                return Page(result, begin, served_end, cached=True)
        page = await self.client.search_biblio(cql, begin, end, deadline=deadline)
        result = _parse_search(page.data)
        if self.cache is not None:
            self.cache.set(key, (result, page.end))
        return Page(result, page.begin, page.end, cached=False)


# --- collector -------------------------------------------------------------------------


@dataclass
class _Meta:
    total_hits_raw: int = 0
    returned_total: int = 0
    filtered_out: dict[str, int] = field(default_factory=dict)
    duplicates_dropped: int = 0
    windows_used: int = 0
    truncated: bool = False
    hits_per_name: dict[str, int] | None = None
    unattributed: int = 0
    warnings: list[str] = field(default_factory=list)
    warnings_omitted: int = 0

    def warn(self, message: str) -> None:
        if message in self.warnings:
            return
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(message)
        else:
            self.warnings_omitted += 1


class Collector:
    def __init__(
        self,
        settings: Settings,
        source: PageSource,
        codec: CursorCodec,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s = settings
        self._source = source
        self._codec = codec
        self._clock = clock

    # -- state ----------------------------------------------------------------------

    def _initial_state(self, params: SearchParams) -> dict[str, Any]:
        chunks = params.initial_chunks(self._s.ops_max_terms)
        meta = _Meta(hits_per_name={n: 0 for n in params.names} if params.is_name_search else None)
        return {
            "params": params.to_json(),
            "chunks": chunks,
            "ci": 0,
            "win": [[params.date_from, params.date_to]],
            "off": 1,
            "skip": 0,
            "counted": False,
            "done": False,
            "m": asdict(meta),
        }

    def _load(self, cursor: str) -> tuple[SearchParams, dict[str, Any], _Meta]:
        state = self._codec.decode(cursor)
        params = SearchParams.from_json(state.get("params") or {})
        required = {"m", "chunks", "ci", "win", "off", "skip", "counted", "done"}
        if not required <= state.keys():
            raise CursorError("cursor carries an invalid state")
        try:
            meta = _Meta(**state["m"])
        except TypeError as exc:
            raise CursorError("cursor carries an invalid state") from exc
        return params, state, meta

    # -- main loop --------------------------------------------------------------------

    async def run(
        self, params: SearchParams | None = None, *, cursor: str | None = None
    ) -> dict[str, Any]:
        if cursor:
            expected = params
            params, st, meta = self._load(cursor)
            if expected is not None and expected != params:
                raise CursorError(
                    "next_cursor belongs to a different search: pass it back with exactly "
                    "the arguments of the call that returned it"
                )
        else:
            if params is None:
                raise ValueError("params or cursor required")
            st = self._initial_state(params)
            meta = _Meta(**st["m"])

        deadline = self._clock() + self._s.ops_call_budget_s
        char_budget = self._s.ops_page_max_chars - ENVELOPE_RESERVE_CHARS
        char_budget -= len(json.dumps(asdict(meta), ensure_ascii=False))
        out: list[dict[str, Any]] = []
        chars = 0
        network_calls = 0
        slowest_s = 0.0  # longest network fetch in this call: predicts the next one
        error: OpsError | None = None
        stop = False

        while not stop and not st["done"] and st["ci"] < len(st["chunks"]):
            if not st["win"]:
                st["ci"] += 1
                st["win"] = [[params.date_from, params.date_to]]
                self._reset_window(st)
                continue
            ci = st["ci"]
            spec = params.spec(st["chunks"][ci], ci)
            start, end = (date.fromisoformat(d) for d in st["win"][0])
            begin = st["off"]
            cql, last_pos = spec.cql(start, end), begin + self._s.ops_max_range - 1
            # Stop before a request that would likely end past the budget (A4: the
            # caller's own timeout is not far behind). Cached pages are free.
            if (
                network_calls
                and self._clock() + slowest_s > deadline
                and not self._source.has(cql, begin, last_pos)
            ):
                break
            fetch_started = self._clock()
            try:
                page = await self._source.fetch(cql, begin, last_pos, deadline)
            except BudgetExhausted as exc:
                if exc.last_error is not None:
                    error = exc.last_error
                meta.warn(
                    f"time budget reached while OPS asked to wait {exc.wait_s:.0f}s; "
                    "call again with next_cursor"
                )
                break
            except OpsError as exc:
                if self._recover(exc, st, meta, params):
                    continue
                error = exc
                break
            if not page.cached:
                network_calls += 1
                slowest_s = max(slowest_s, self._clock() - fetch_started)

            result = page.result
            if begin == 1 and not st["counted"]:
                if result.total > self._s.ops_bisect_threshold and start < end:
                    mid = start + timedelta(days=(end - start).days // 2)
                    st["win"][0:1] = [
                        [start.isoformat(), mid.isoformat()],
                        [(mid + timedelta(days=1)).isoformat(), end.isoformat()],
                    ]
                    continue
                if result.total > self._s.ops_bisect_threshold:
                    meta.truncated = result.total > OPS_MAX_POSITION or meta.truncated
                    meta.warn(
                        f"{start}: {result.total} hits in a single day exceed the bisection "
                        f"threshold; OPS serves only the first {OPS_MAX_POSITION}"
                    )
                st["counted"] = True
                meta.windows_used += 1
                meta.total_hits_raw += result.total

            last = min(result.total, OPS_MAX_POSITION)
            records = result.records
            while st["skip"] < len(records):
                rec = records[st["skip"]]
                if not kind_matches(rec.kind, list(params.kind)):
                    key = rec.kind or "?"
                    meta.filtered_out[key] = meta.filtered_out.get(key, 0) + 1
                    st["skip"] += 1
                    continue
                matched = self._matched_names(rec, params)
                if self._is_duplicate(rec, matched, st, params):
                    meta.duplicates_dropped += 1
                    st["skip"] += 1
                    continue
                if meta.returned_total >= params.max_results:
                    meta.truncated = True
                    meta.warn(f"max_results={params.max_results} reached; collection stopped")
                    st["done"] = True
                    break
                item = rec.to_dict(include_abstract=params.include_abstract)
                if params.is_name_search:
                    item["matched_names"] = matched
                size = len(json.dumps(item, ensure_ascii=False)) + 2
                if out and chars + size > char_budget:
                    stop = True
                    break
                out.append(item)
                chars += size
                st["skip"] += 1
                meta.returned_total += 1
                if rec.kind_conflict:
                    meta.warn(
                        f"{rec.publication_number}: kind {rec.kind} but the number suggests "
                        f"{rec.kind_from_number}; both kept"
                    )
                if params.is_name_search:
                    if matched:
                        self._count_hits(meta, matched, st)
                    else:
                        meta.unattributed += 1
            if stop or st["done"]:
                break

            # Page fully processed: next page, or next window.
            next_begin = page.end + 1
            if not records or next_begin > last:
                if not records and begin <= last:
                    meta.warn(
                        f"{start}..{end}: OPS declared {result.total} hits but served none "
                        f"from position {begin}"
                    )
                    meta.truncated = True
                st["win"].pop(0)
                self._reset_window(st)
            else:
                st["off"] = next_begin
                st["skip"] = 0

        complete = error is None and (st["done"] or st["ci"] >= len(st["chunks"]))
        if complete and meta.unattributed:
            meta.warn(
                f"{meta.unattributed} record(s) returned by OPS carry none of the requested "
                "names in a visible form (matched_names is empty)"
            )
        st["m"] = asdict(meta)
        next_cursor = None if complete else self._codec.encode(st)
        log_event(
            log,
            "collect",
            tool=params.tool,
            returned=len(out),
            returned_total=meta.returned_total,
            complete=complete,
            network_calls=network_calls,
            error=str(error) if error else None,
        )
        return self._envelope(params, st, meta, out, complete, next_cursor, error)

    # -- helpers -------------------------------------------------------------------------

    @staticmethod
    def _reset_window(st: dict[str, Any]) -> None:
        st["off"], st["skip"], st["counted"] = 1, 0, False

    @staticmethod
    def _untouched(st: dict[str, Any]) -> bool:
        return st["off"] == 1 and st["skip"] == 0 and not st["counted"]

    def _recover(
        self, exc: OpsError, st: dict[str, Any], meta: _Meta, params: SearchParams
    ) -> bool:
        """Errors that a *different* request can fix (see errors.py)."""
        ci = st["ci"]
        if exc.code is ErrorCode.QUERY_TOO_LARGE and self._untouched(st):
            chunk = st["chunks"][ci]
            full = [params.date_from, params.date_to]
            if len(chunk) >= 2 and st["win"] == [full]:
                mid = len(chunk) // 2
                st["chunks"][ci : ci + 1] = [chunk[:mid], chunk[mid:]]
                meta.warn("OPS rejected a query as too large (413): OR-list split in two")
                return True
        if exc.code is ErrorCode.QUERY_TIMEOUT and self._untouched(st):
            start, end = (date.fromisoformat(d) for d in st["win"][0])
            if start < end:
                mid = start + timedelta(days=(end - start).days // 2)
                st["win"][0:1] = [
                    [start.isoformat(), mid.isoformat()],
                    [(mid + timedelta(days=1)).isoformat(), end.isoformat()],
                ]
                return True
        return False

    @staticmethod
    def _matched_names(rec: Record, params: SearchParams) -> dict[str, str]:
        if not params.is_name_search:
            return {}
        names = rec.applicant_names_all if params.tool == "applicant" else rec.inventor_names_all
        return match_names(names, list(params.names))

    @staticmethod
    def _count_hits(meta: _Meta, matched: dict[str, str], st: dict[str, Any]) -> None:
        """Count a record once per name, at the chunk that owns the count.

        Current-chunk names always count. Later-chunk names count now only on
        an exact match, because that chunk will drop the record as a duplicate;
        on a "contains" match the later chunk re-emits it and counts it there.
        Earlier-chunk names were counted when their chunk returned the record.
        """
        assert meta.hits_per_name is not None
        chunks = st["chunks"]
        current = set(chunks[st["ci"]])
        later = {v for chunk in chunks[st["ci"] + 1 :] for v in chunk}
        for name, how in matched.items():
            if name in current or (name in later and how == "exact"):
                meta.hits_per_name[name] = meta.hits_per_name.get(name, 0) + 1

    @staticmethod
    def _is_duplicate(
        rec: Record, matched: dict[str, str], st: dict[str, Any], params: SearchParams
    ) -> bool:
        earlier = [v for chunk in st["chunks"][: st["ci"]] for v in chunk]
        if not earlier:
            return False
        if params.is_name_search:
            return any(matched.get(name) == "exact" for name in earlier)
        return any(ipc_matches(code, q) for code in rec.ipc for q in earlier)

    def _envelope(
        self,
        params: SearchParams,
        st: dict[str, Any],
        meta: _Meta,
        records: list[dict[str, Any]],
        complete: bool,
        next_cursor: str | None,
        error: OpsError | None,
    ) -> dict[str, Any]:
        first = params.spec(st["chunks"][0], 0)
        warnings = list(meta.warnings)
        if meta.warnings_omitted:
            warnings.append(f"... {meta.warnings_omitted} more warning(s) omitted")
        envelope: dict[str, Any] = {
            "query": first.cql(
                date.fromisoformat(params.date_from), date.fromisoformat(params.date_to)
            ),
            "chunks": len(st["chunks"]),
            "complete": complete,
            "next_cursor": next_cursor,
            "total_hits_raw": meta.total_hits_raw,
            "returned": len(records),
            "returned_total": meta.returned_total,
            "filtered_out": dict(meta.filtered_out),
            "duplicates_dropped": meta.duplicates_dropped,
            "windows_used": meta.windows_used,
            "truncated": meta.truncated,
            "abstracts_included": params.include_abstract,
        }
        if params.is_name_search:
            envelope["hits_per_name"] = dict(meta.hits_per_name or {})
        envelope["records"] = records
        envelope["warnings"] = warnings
        envelope["error"] = error.to_client() if error else None
        return envelope
