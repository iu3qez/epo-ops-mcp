"""Phase 1 live probe of EPO OPS v3.2 search behaviour.

Standalone on purpose: it uses httpx directly, not the epo_ops_mcp package, so it
checks the assumptions the package was built on rather than the package itself.

    OPS_CONSUMER_KEY=... OPS_CONSUMER_SECRET=... \
        uv run python scripts/probe.py --out /some/dir [--month 2026-10]

Every response (status, relevant headers, body) is saved under --out; a summary of
each check goes to stdout. Credentials are read from the environment and never
printed. Requests are paced on the `search` limit announced by X-Throttling-Control.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

BASE = "https://ops.epo.org/3.2"
SEARCH = f"{BASE}/rest-services/published-data/search/biblio"
KEEP_HEADERS = (
    "x-throttling-control",
    "retry-after",
    "x-individualquotaperhour-used",
    "x-registeredquotaperweek-used",
    "x-registeredpayingquotaperweek-used",
    "x-rejection-reason",
    "content-length",
    "content-type",
)
THROTTLE_RE = re.compile(r"search=(\w+):(\d+)")


class Probe:
    def __init__(self, out: Path) -> None:
        key = os.environ.get("OPS_CONSUMER_KEY", "")
        secret = os.environ.get("OPS_CONSUMER_SECRET", "")
        if not key or not secret:
            sys.exit("OPS_CONSUMER_KEY and OPS_CONSUMER_SECRET must be set")
        self.http = httpx.Client(timeout=60)
        self.auth = (key, secret)
        self.token = ""
        self.out = out
        self.out.mkdir(parents=True, exist_ok=True)
        self.interval = 13.0
        self.last_sent = 0.0
        self.n = 0

    def _token(self) -> str:
        r = self.http.post(
            f"{BASE}/auth/accesstoken",
            auth=self.auth,
            data={"grant_type": "client_credentials"},
        )
        r.raise_for_status()
        return r.json()["access_token"]

    def search(
        self, label: str, cql: str, rng: str = "1-25", *, range_in_body: bool = False
    ) -> dict:
        if not self.token:
            self.token = self._token()
        wait = self.last_sent + self.interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        body = "q=" + quote(cql, safe="")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "text/plain",
        }
        if range_in_body:
            body += f"&Range={rng}"
        else:
            headers["X-OPS-Range"] = rng
        self.last_sent = time.monotonic()
        r = self.http.post(SEARCH, content=body.encode(), headers=headers)
        self.n += 1
        kept = {k: v for k, v in r.headers.items() if k.lower() in KEEP_HEADERS}
        m = THROTTLE_RE.search(r.headers.get("x-throttling-control", ""))
        if m:
            color, limit = m.group(1), int(m.group(2))
            self.interval = 60 / max(limit, 1) * 1.1
            if color == "black":
                self.interval = max(self.interval, int(r.headers.get("retry-after", 60000)) / 1000)
        try:
            data = r.json()
        except ValueError:
            data = None
        rec = {
            "label": label,
            "cql": cql,
            "range": rng,
            "range_in_body": range_in_body,
            "status": r.status_code,
            "nbytes": len(r.content),
            "headers": kept,
            "json": data,
            "text": None if data is not None else r.text[:4000],
        }
        name = f"{self.n:02d}_{label}.json"
        (self.out / name).write_text(json.dumps(rec, ensure_ascii=False, indent=1))
        return rec


# --- helpers over BadgerFish ---------------------------------------------------


def as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def search_result(rec: dict) -> dict:
    return ((rec.get("json") or {}).get("ops:world-patent-data") or {}).get(
        "ops:biblio-search"
    ) or {}


def total(rec: dict):
    v = search_result(rec).get("@total-result-count")
    return int(v) if v is not None else None


def documents(rec: dict) -> list[dict]:
    res = (search_result(rec).get("ops:search-result") or {}).get("exchange-documents")
    out = []
    for item in as_list(res):
        out.extend(as_list(item.get("exchange-document")))
    return out


def pub_id(doc: dict) -> str:
    return f"{doc.get('@country')}{doc.get('@doc-number')}{doc.get('@kind')}"


def ipcr_entries(doc: dict) -> list[dict]:
    biblio = doc.get("bibliographic-data") or {}
    cls = (biblio.get("classifications-ipcr") or {}).get("classification-ipcr")
    return [
        {"sequence": c.get("@sequence"), "text": (c.get("text") or {}).get("$")}
        for c in as_list(cls)
    ]


def names(doc: dict, kind: str, fmt: str) -> list[str]:
    parties = (doc.get("bibliographic-data") or {}).get("parties") or {}
    group = parties.get(f"{kind}s") or {}
    out = []
    for p in as_list(group.get(kind)):
        if p.get("@data-format") != fmt:
            continue
        nm = ((p.get(f"{kind}-name") or {}).get("name") or {}).get("$")
        if nm:
            out.append(nm.strip())
    return out


def error_text(rec: dict) -> str:
    if rec["status"] == 200:
        return ""
    j = rec.get("json")
    if j:
        return json.dumps(j, ensure_ascii=False)[:300]
    return (rec.get("text") or "")[:300]


def show(rec: dict, extra: str = "") -> None:
    err = error_text(rec)
    print(
        f"  [{rec['status']}] total={total(rec)} docs={len(documents(rec))} "
        f"bytes={rec['nbytes']} {extra}{(' ERR ' + err) if err else ''}"
    )


def q(s: str) -> str:
    return '"' + s.replace('"', "") + '"'


# --- checks --------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--month", default="2026-10", help="YYYY-MM publication month")
    args = ap.parse_args()

    y, m = map(int, args.month.split("-"))
    last = calendar.monthrange(y, m)[1]
    pd = f'pd within "{y}{m:02d}01 {y}{m:02d}{last:02d}"'
    p = Probe(args.out)

    print("1. JSON shape (ic=C14C, one month, CN), all hits")
    base = p.search("p1_c14c", f"ic=C14C and {pd} and pn=CN", "1-100")
    show(base)
    docs = documents(base)
    c14c_ids = {pub_id(d) for d in docs}

    print("\n2. hierarchical ic= and quoting of groups")
    for label, cql in [
        ("p2_c14c3_16", f"ic=C14C3/16 and {pd} and pn=CN"),
        ("p2_c14c3_16_quoted", f'ic="C14C3/16" and {pd} and pn=CN'),
        ("p2_c14c3", f"ic=C14C3 and {pd} and pn=CN"),
        ("p2_c14c3_00", f"ic=C14C3/00 and {pd} and pn=CN"),
    ]:
        rec = p.search(label, cql, "1-100")
        ids = {pub_id(d) for d in documents(rec)}
        show(rec, f"subset_of_C14C={ids <= c14c_ids} not_in_C14C={sorted(ids - c14c_ids)[:5]}")

    print("\n5. main IPC: sequence attribute vs fixed-width text")
    for d in docs[:8]:
        print(f"  {pub_id(d)}")
        for e in ipcr_entries(d):
            print(f"     seq={e['sequence']!s:>3} {e['text']!r}")

    print("\n6. quota header units (header vs response bytes)")
    print(f"  headers={base['headers']}")

    print("\n4. Range in the POST body instead of X-OPS-Range")
    rec = p.search("p4_range_body", f"ic=C14C and {pd} and pn=CN", "1-5", range_in_body=True)
    rng = search_result(rec).get("ops:range") or {}
    show(rec, f"range_returned={rng.get('@begin')}-{rng.get('@end')}")

    # Names for the term-count checks, taken from the documents above.
    cjk, latin = [], []
    for d in docs:
        for nm in names(d, "applicant", "original"):
            if nm not in cjk and re.search(r"[一-鿿]", nm):
                cjk.append(nm)
        for nm in names(d, "applicant", "epodoc"):
            if nm not in latin:
                latin.append(nm)
    print(f"\n   collected {len(cjk)} CJK and {len(latin)} epodoc applicant names")

    print("\n3a. term limit with single-token values (ic=...): no limit up to 201")
    codes = [
        f"{s}0{d}{c}" for s in "ABDEFGH" for d in "123456789" for c in "BCDFGHJKLMN"
    ]  # syntactically valid subclasses, most of them empty
    for n in (21, 81, 201):
        cql = "(" + " or ".join(f"ic={c}" for c in codes[: n - 1]) + f") and {pd}"
        show(p.search(f"p3a_ic_{n}terms", cql), f"terms={n}")

    print("\n3b. quoted names at 60 terms (58 names + pd + pn); 404 = parsed, no hits")
    fake_cjk = [f"测试申请人有限公司{chr(0x4E00 + i)}{chr(0x4E80 + i)}" for i in range(58)]
    fake_latin = [f"ALPHA BRAVO CHARLIE DELTA CO{i}" for i in range(58)]
    for label, vals in [("p3b_cjk_58", fake_cjk), ("p3b_latin5w_58", fake_latin)]:
        cql = "(" + " or ".join(f"pa={q(v)}" for v in vals) + f") and {pd} and pn=CN"
        show(p.search(label, cql), f"cql_len={len(cql)}")

    print("\n3c. the LAST of 58 OR-ed names is still honoured (no silent truncation)")
    if cjk:
        vals = [*fake_cjk[:57], cjk[0]]
        cql = "(" + " or ".join(f"pa={q(v)}" for v in vals) + f") and {pd} and pn=CN"
        show(p.search("p3c_real_name_last", cql), f"real name={cjk[0]} -> expect hits")

    print("\n7. zero hits")
    rec = p.search("p7_zero", f'pa="zzqxnonexistentapplicant" and {pd} and pn=CN')
    show(rec)

    print("\n8. pa= exact vs partial (CJK and epodoc)")
    if cjk:
        full = cjk[0]
        for label, val in [
            ("p8_cjk_full", full),
            ("p8_cjk_prefix", full[: max(2, len(full) // 2)]),
            ("p8_cjk_inner", full[1:-1] if len(full) > 3 else full),
        ]:
            rec = p.search(label, f"pa={q(val)} and {pd} and pn=CN")
            show(rec, f"value={val}")
    if latin:
        full = latin[0]
        first = full.split()[0]
        for label, val in [("p8_latin_full", full), ("p8_latin_firstword", first)]:
            rec = p.search(label, f"pa={q(val)} and {pd} and pn=CN")
            show(rec, f"value={val}")

    print(f"\n{p.n} search requests; raw responses in {args.out}")


if __name__ == "__main__":
    main()
