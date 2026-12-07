"""A tiny in-memory OPS that understands the CQL our builders produce.

It filters a list of synthetic documents by window, country and the OR-list,
and serves them as BadgerFish pages, so collector tests exercise bisection,
paging, chunking and dedup end to end without HTTP.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from epo_ops_mcp.client import BudgetExhausted, SearchPage
from epo_ops_mcp.errors import OpsError
from epo_ops_mcp.normalize import ipc_matches

_WINDOW_RE = re.compile(r'pd within "(\d{8}) (\d{8})"')
_TERM_RE = re.compile(r'\b(ic|pa|in|txt)=("(?:[^"\\]|\\.)*"|[^\s()]+)')


@dataclass
class Doc:
    number: str
    day: date
    kind: str = "A"
    applicants: list[str] = field(default_factory=lambda: ["示例公司"])
    inventors: list[str] = field(default_factory=lambda: ["张三"])
    ipc: list[str] = field(default_factory=lambda: ["C14C3/00"])
    text: str = "leather"
    abstract: str | None = "本发明公开了一种皮革。"

    def badgerfish(self) -> dict:
        def ipc_text(code: str) -> str:
            sub, grp = code[:4], code[4:]
            main, minor = grp.split("/")
            return f"{sub}{main:>4}/{minor:>6}            A I"

        doc = {
            "@country": "CN",
            "@doc-number": self.number,
            "@kind": self.kind,
            "@family-id": "1" + self.number,
            "bibliographic-data": {
                "publication-reference": {
                    "document-id": [
                        {
                            "@document-id-type": "docdb",
                            "country": {"$": "CN"},
                            "doc-number": {"$": self.number},
                            "kind": {"$": self.kind},
                            "date": {"$": self.day.strftime("%Y%m%d")},
                        }
                    ]
                },
                "classifications-ipcr": {
                    "classification-ipcr": [
                        {"@sequence": str(i + 1), "text": {"$": ipc_text(c)}}
                        for i, c in enumerate(self.ipc)
                    ]
                },
                "parties": {
                    "applicants": {
                        "applicant": [
                            {
                                "@sequence": str(i + 1),
                                "@data-format": "original",
                                "applicant-name": {"name": {"$": n}},
                            }
                            for i, n in enumerate(self.applicants)
                        ]
                    },
                    "inventors": {
                        "inventor": [
                            {
                                "@sequence": str(i + 1),
                                "@data-format": "original",
                                "inventor-name": {"name": {"$": n}},
                            }
                            for i, n in enumerate(self.inventors)
                        ]
                    },
                },
                "invention-title": {"@lang": "ol", "$": f"标题{self.number}"},
            },
        }
        if self.abstract:
            doc["abstract"] = {"@lang": "ol", "p": {"$": self.abstract}}
        return {"exchange-document": doc}


def _unquote(value: str) -> str:
    if value.startswith('"'):
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


class FakeOps:
    def __init__(self, docs: list[Doc], *, clock=None, seconds_per_call: float = 0.0):
        self.docs = sorted(docs, key=lambda d: (d.day, d.number))
        self.calls: list[tuple[str, int, int]] = []
        self.clock = clock
        self.seconds_per_call = seconds_per_call
        self.fail: dict[int, Exception] = {}  # call index -> exception to raise
        self.max_or_values: int | None = None  # simulate 413 above this

    def status(self) -> dict:
        return {"fake": True, "calls": len(self.calls)}

    def matching(self, cql: str) -> list[Doc]:
        lo, hi = (
            date(int(s[:4]), int(s[4:6]), int(s[6:])) for s in _WINDOW_RE.search(cql).groups()
        )
        terms = [(f, _unquote(v)) for f, v in _TERM_RE.findall(cql)]
        ors = [(f, v) for f, v in terms if f != "txt"]
        txt = [v for f, v in terms if f == "txt"]

        def hit(doc: Doc) -> bool:
            if not lo <= doc.day <= hi:
                return False
            if txt and not all(t in doc.text for t in txt):
                return False
            if not ors:
                return True
            for f, v in ors:
                if f == "ic" and any(ipc_matches(c, v) for c in doc.ipc):
                    return True
                if f == "pa" and any(v in n for n in doc.applicants):
                    return True
                if f == "in" and any(v in n for n in doc.inventors):
                    return True
            return False

        return [d for d in self.docs if hit(d)]

    async def search_biblio(self, cql, begin, end, *, deadline=None) -> SearchPage:
        index = len(self.calls)
        self.calls.append((cql, begin, end))
        if index in self.fail:
            exc = self.fail.pop(index)
            raise exc
        if self.max_or_values is not None and cql.count(" or ") + 1 > self.max_or_values:
            from epo_ops_mcp.errors import ErrorCode

            raise OpsError(ErrorCode.QUERY_TOO_LARGE, "too many terms", http_status=413)
        if self.clock is not None:
            if deadline is not None and self.clock() > deadline:
                raise BudgetExhausted(0.0)
            self.clock.advance(self.seconds_per_call)
        hits = self.matching(cql)
        if not hits:
            return SearchPage(None, begin, end, 0, 0.0)
        served = hits[begin - 1 : min(end, 2000)]
        data = {
            "ops:world-patent-data": {
                "ops:biblio-search": {
                    "@total-result-count": str(len(hits)),
                    "ops:search-result": {"exchange-documents": [d.badgerfish() for d in served]},
                }
            }
        }
        return SearchPage(data, begin, end, 0, 0.0)


def spread(n: int, start: date, days: int, *, kind="A", prefix="1", **kw) -> list[Doc]:
    return [
        Doc(f"{prefix}{i:08d}", start + timedelta(days=i % days), kind=kind, **kw) for i in range(n)
    ]
