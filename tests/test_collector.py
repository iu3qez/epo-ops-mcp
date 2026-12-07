from datetime import date

import pytest

from epo_ops_mcp import collector as collector_mod
from epo_ops_mcp.cache import TTLCache
from epo_ops_mcp.client import BudgetExhausted
from epo_ops_mcp.collector import Collector, PageSource, SearchParams
from epo_ops_mcp.cql import QueryError
from epo_ops_mcp.cursor import CursorCodec, CursorError
from epo_ops_mcp.errors import ErrorCode, OpsError
from tests.conftest import make_settings
from tests.fake_ops import Doc, FakeOps, spread

D0 = date(2026, 10, 1)
OCT = {"date_from": "2026-10-01", "date_to": "2026-10-31"}


def setup(ops, clock, *, cache=True, **settings):
    s = make_settings(**{"ops_max_range": 10, "ops_bisect_threshold": 50, **settings})
    source = PageSource(ops, TTLCache(500, 3600, clock=clock) if cache else None)
    return Collector(s, source, CursorCodec("test-secret"), clock=clock)


def params(tool="ipc", **kw):
    base = {"ipc": ["C14C"]} if tool in ("ipc",) else {}
    return SearchParams.create(tool, **{**OCT, **base, **kw})


async def drain(col, p):
    """Run to completion; return (all records, list of envelopes)."""
    pages = [await col.run(p)]
    while not pages[-1]["complete"]:
        assert pages[-1]["next_cursor"], pages[-1]
        pages.append(await col.run(cursor=pages[-1]["next_cursor"]))
        assert len(pages) < 500
    return [r for page in pages for r in page["records"]], pages


def numbers(records):
    return [r["publication_number"] for r in records]


# 1. bisection -------------------------------------------------------------------------


async def test_bisection_has_no_overlap_and_loses_nothing(clock):
    docs = spread(130, D0, 31)  # > threshold 50 over the month
    ops = FakeOps(docs)
    records, pages = await drain(setup(ops, clock), params())
    assert sorted(numbers(records)) == sorted(f"CN{d.number}A" for d in docs)
    assert len(set(numbers(records))) == len(records)
    last = pages[-1]
    assert last["windows_used"] > 1
    assert last["total_hits_raw"] == 130  # leaf windows only: no double counting
    assert last["truncated"] is False
    # Leaf windows tile the month without overlap.
    import re

    windows = sorted(
        {re.search(r'within "(\d+) (\d+)"', c).groups() for c, b, _ in ops.calls if b == 1}
    )
    leaves = [
        w for w in windows if not any(o != w and o[0] >= w[0] and o[1] <= w[1] for o in windows)
    ]
    covered = []
    for lo, hi in leaves:
        covered.extend(range(int(lo[-2:]), int(hi[-2:]) + 1))
    assert sorted(covered) == list(range(1, 32))


async def test_single_day_over_threshold_warns(clock, monkeypatch):
    monkeypatch.setattr(collector_mod, "OPS_MAX_POSITION", 60)
    docs = spread(70, date(2026, 10, 15), 1)
    records, pages = await drain(setup(ops := FakeOps(docs), clock), params())
    last = pages[-1]
    assert last["truncated"] is True
    assert any("single day" in w for w in last["warnings"])
    assert len(records) == 60
    assert all(b <= 60 for _, b, _ in ops.calls)


# 2. pagination ------------------------------------------------------------------------


async def test_pagination_over_several_pages(clock):
    docs = spread(35, D0, 10)
    ops = FakeOps(docs)
    records, pages = await drain(setup(ops, clock), params())
    assert len(records) == 35
    assert [b for _, b, _ in ops.calls] == [1, 11, 21, 31]
    assert pages[-1]["windows_used"] == 1
    assert pages[-1]["next_cursor"] is None


# 3. budgets ---------------------------------------------------------------------------


async def test_time_budget_returns_cursor_and_resumes(clock):
    docs = spread(45, D0, 10)
    ops = FakeOps(docs, clock=clock, seconds_per_call=20)
    col = setup(ops, clock, ops_call_budget_s=45)
    first = await col.run(params())
    assert first["complete"] is False
    # 20 s per call: after two calls (40 s) a third would end at 60 s > 45 s budget.
    assert first["returned"] == 20
    assert first["error"] is None
    records, _ = await drain(col, params())
    assert len(records) == 45


async def test_char_budget_limits_page_size(clock):
    docs = spread(20, D0, 5)
    col = setup(FakeOps(docs), clock, ops_page_max_chars=4000)
    first = await col.run(params(include_abstract=True))
    assert 0 < first["returned"] < 20
    import json

    assert len(json.dumps(first, ensure_ascii=False)) <= 4000 + 600
    records, _ = await drain(col, params(include_abstract=True))
    assert len(records) == 20


async def test_budget_exhausted_by_client_keeps_position(clock):
    docs = spread(25, D0, 5)
    ops = FakeOps(docs)
    throttled = OpsError(ErrorCode.THROTTLED, "robot", retry_after_s=60)
    ops.fail[1] = BudgetExhausted(60.0, throttled)
    col = setup(ops, clock)
    first = await col.run(params())
    assert first["returned"] == 10
    assert first["complete"] is False
    assert first["error"]["code"] == "throttled"
    assert any("time budget" in w for w in first["warnings"])
    rest, _ = await drain(col, params())
    second = await col.run(cursor=first["next_cursor"])
    assert second["returned"] > 0
    assert len(rest) == 25


# 4. resume identical with and without cache --------------------------------------------


@pytest.mark.parametrize("cache", [True, False])
async def test_resume_is_identical_with_and_without_cache(clock, cache):
    docs = spread(90, D0, 31) + spread(30, D0, 31, kind="U", prefix="2")
    reference, _ = await drain(setup(FakeOps(docs), clock, ops_page_max_chars=10**6), params())
    small, pages = await drain(
        setup(FakeOps(docs), clock, cache=cache, ops_page_max_chars=3000), params()
    )
    assert len(pages) > 3
    assert small == reference


# 5. tampered cursor -------------------------------------------------------------------


async def test_tampered_cursor_is_rejected(clock):
    col = setup(FakeOps(spread(30, D0, 5)), clock, ops_page_max_chars=3000)
    first = await col.run(params())
    body, sig = first["next_cursor"].split(".")
    with pytest.raises(CursorError):
        await col.run(cursor=body[:-4] + "AAAA." + sig)
    other = Collector(make_settings(), col._source, CursorCodec("another-secret"))
    with pytest.raises(CursorError):
        await other.run(cursor=first["next_cursor"])


# 6. dedup across chunks ---------------------------------------------------------------


async def test_dedup_across_name_chunks(clock):
    docs = [
        Doc("100000001", D0, applicants=["甲公司", "丙公司"]),  # chunk 0 and chunk 1
        Doc("100000002", D0, applicants=["丙公司"]),
        Doc("100000003", D0, applicants=["甲公司研究院", "丙公司"]),  # contains only
    ]
    ops = FakeOps(docs)
    # max_terms 4 - pd - pn = 2 names per chunk
    col = setup(ops, clock, ops_max_terms=4)
    p = params("applicant", names=["甲公司", "乙公司", "丙公司"])
    records, pages = await drain(col, p)
    last = pages[-1]
    assert last["chunks"] == 2
    got = numbers(records)
    assert got.count("CN100000001A") == 1  # exact match on an earlier chunk: dropped
    assert got.count("CN100000003A") == 2  # "contains" is not trusted: duplicate, not loss
    assert "CN100000002A" in got
    assert last["duplicates_dropped"] == 1
    assert last["hits_per_name"] == {"甲公司": 2, "乙公司": 0, "丙公司": 4}
    first = next(r for r in records if r["publication_number"] == "CN100000003A")
    assert first["matched_names"] == {"甲公司": "contains", "丙公司": "exact"}


async def test_dedup_across_ipc_chunks(clock):
    docs = [
        Doc("100000001", D0, ipc=["C14C3/00", "D06N3/00"]),
        Doc("100000002", D0, ipc=["D06N3/00"]),
    ]
    col = setup(FakeOps(docs), clock, ops_max_terms=3)  # 1 code per chunk
    records, pages = await drain(col, params(ipc=["C14C", "D06N"]))
    assert sorted(numbers(records)) == ["CN100000001A", "CN100000002A"]
    assert pages[-1]["duplicates_dropped"] == 1


# 7. kind filter -----------------------------------------------------------------------


async def test_filtered_out_counts(clock):
    docs = (
        spread(12, D0, 5)
        + spread(7, D0, 5, kind="U", prefix="2")
        + [Doc("300000001", D0, kind="S")]
    )
    records, pages = await drain(setup(FakeOps(docs), clock), params())
    last = pages[-1]
    assert len(records) == 12
    assert last["filtered_out"] == {"U": 7, "S": 1}
    assert last["total_hits_raw"] == 20
    both, _ = await drain(setup(FakeOps(docs), clock), params(kind=["A", "U"]))
    assert len(both) == 19


# 8. zero results ----------------------------------------------------------------------


async def test_name_with_zero_results(clock):
    docs = [Doc("100000001", D0, inventors=["石文娇"])]
    col = setup(FakeOps(docs), clock)
    page = await col.run(params("inventor", names=["辜海彬"]))
    assert page["complete"] is True
    assert page["error"] is None
    assert page["records"] == []
    assert page["hits_per_name"] == {"辜海彬": 0}
    assert page["total_hits_raw"] == 0


# 9. include_abstract on a cached query -------------------------------------------------


async def test_abstracts_from_cache_without_ops_calls(clock):
    ops = FakeOps(spread(15, D0, 5))
    col = setup(ops, clock)
    without, _ = await drain(col, params())
    calls = len(ops.calls)
    assert all(r["abstract"] is None for r in without)
    with_abs, pages = await drain(col, params(include_abstract=True))
    assert len(ops.calls) == calls
    assert all(r["abstract"] for r in with_abs)
    assert pages[-1]["abstracts_included"] is True


# errors -------------------------------------------------------------------------------


async def test_error_midway_keeps_records_and_cursor(clock):
    ops = FakeOps(spread(30, D0, 5))
    ops.fail[1] = OpsError(ErrorCode.SERVER_ERROR, "boom", http_status=500)
    col = setup(ops, clock)
    first = await col.run(params())
    assert first["returned"] == 10
    assert first["complete"] is False
    assert first["error"]["code"] == "server_error"
    assert first["next_cursor"]
    rest = await col.run(cursor=first["next_cursor"])
    assert rest["complete"] is True
    assert rest["returned_total"] == 30


async def test_413_splits_the_or_list(clock):
    docs = [Doc(f"10000000{i}", D0, applicants=[n]) for i, n in enumerate("甲乙丙丁")]
    ops = FakeOps(docs)
    ops.max_or_values = 2
    records, pages = await drain(setup(ops, clock), params("applicant", names=list("甲乙丙丁")))
    assert len(records) == 4
    assert pages[-1]["chunks"] == 2
    assert any("413" in w for w in pages[-1]["warnings"])


async def test_max_results_truncates(clock):
    records, pages = await drain(setup(FakeOps(spread(30, D0, 5)), clock), params(max_results=12))
    assert len(records) == 12
    assert pages[-1]["truncated"] is True
    assert pages[-1]["complete"] is True


async def test_kind_conflict_warning(clock):
    docs = [Doc("200000001", D0, kind="A")]
    page = await setup(FakeOps(docs), clock).run(params())
    assert page["records"][0]["kind_from_number"] == "U"
    assert any("both kept" in w for w in page["warnings"])


async def test_fulltext_query_and_envelope(clock):
    docs = [Doc("100000001", D0, text="leather finishing"), Doc("100000002", D0, text="steel")]
    page = await setup(FakeOps(docs), clock).run(
        params("fulltext", text="leather", ipc=["C14C", "D06N"])
    )
    assert page["query"] == (
        'txt=leather and (ic=C14C or ic=D06N) and pd within "20261001 20261031" and pn=CN'
    )
    assert numbers(page["records"]) == ["CN100000001A"]
    assert "hits_per_name" not in page
    assert set(page) >= {
        "complete",
        "next_cursor",
        "total_hits_raw",
        "returned",
        "returned_total",
        "filtered_out",
        "windows_used",
        "truncated",
        "abstracts_included",
        "records",
        "warnings",
        "error",
    }


def test_params_validation():
    with pytest.raises(QueryError):
        params(kind=[])
    with pytest.raises(QueryError):
        params(kind=["AA"])
    with pytest.raises(QueryError):
        params(date_from="2026-11-01", date_to="2026-10-01")
    with pytest.raises(QueryError):
        params("applicant", names=[" "])
    p = params("applicant", names=[" 甲 ", "甲", "乙"], kind=["a", "A"])
    assert p.names == ("甲", "乙")
    assert p.kind == ("A",)
    assert SearchParams.from_json(p.to_json()) == p
