import json
from datetime import date

import pytest
from fastmcp import Client

from epo_ops_mcp.errors import ErrorCode, OpsError
from epo_ops_mcp.server import Services, create_server
from tests.conftest import KEY, SECRET, make_settings
from tests.fake_ops import Doc, FakeOps, spread

D0 = date(2026, 10, 1)
ARGS = {"date_from": "2026-10-01", "date_to": "2026-10-31"}
TOOLS = {
    "ops_search_ipc",
    "ops_search_fulltext",
    "ops_search_applicant",
    "ops_search_inventor",
    "ops_status",
}


def server_with(ops, **settings):
    s = make_settings(**{"ops_max_range": 10, "epo_cursor_secret": "cursor-secret-xyz", **settings})
    return create_server(s, services=Services(s, client=ops))


async def call(server, tool, args=None):
    async with Client(server) as client:
        result = await client.call_tool(tool, args or {}, raise_on_error=False)
    text = result.content[0].text
    return result.is_error, (text if result.is_error else json.loads(text))


async def test_lists_five_read_only_tools_without_output_schema():
    async with Client(server_with(FakeOps([]))) as client:
        tools = await client.list_tools()
    assert {t.name for t in tools} == TOOLS
    for t in tools:
        assert t.output_schema is None
        assert t.annotations.read_only_hint is True
        assert t.description
    ipc = next(t for t in tools if t.name == "ops_search_ipc")
    assert set(ipc.input_schema["required"]) == {"ipc", "date_from", "date_to"}


async def test_instructions_explain_the_cursor_protocol():
    async with Client(server_with(FakeOps([]))) as client:
        instructions = client.instructions
    assert "next_cursor" in instructions


async def test_ipc_search_returns_json_envelope():
    ops = FakeOps(spread(5, D0, 5) + spread(2, D0, 5, kind="U", prefix="2"))
    is_error, page = await call(server_with(ops), "ops_search_ipc", {"ipc": ["C14C"], **ARGS})
    assert not is_error
    assert page["complete"] is True
    assert page["returned"] == 5
    assert page["filtered_out"] == {"U": 2}
    assert page["records"][0]["publication_number"].startswith("CN1")
    assert page["records"][0]["abstract"] is None


async def test_paging_through_the_tool_with_cursor():
    ops = FakeOps(spread(40, D0, 10))
    server = server_with(ops, ops_page_max_chars=3000)
    args = {"ipc": ["C14C"], **ARGS}
    seen = []
    async with Client(server) as client:
        page = {"complete": False, "next_cursor": None}
        while not page["complete"]:
            call_args = {**args, "cursor": page["next_cursor"]} if page["next_cursor"] else args
            result = await client.call_tool("ops_search_ipc", call_args)
            page = json.loads(result.content[0].text)
            seen.extend(r["publication_number"] for r in page["records"])
    assert len(seen) == len(set(seen)) == 40


async def test_cursor_with_other_arguments_is_rejected():
    server = server_with(FakeOps(spread(40, D0, 10)), ops_page_max_chars=3000)
    _, first = await call(server, "ops_search_ipc", {"ipc": ["C14C"], **ARGS})
    is_error, text = await call(
        server, "ops_search_ipc", {"ipc": ["C14B"], **ARGS, "cursor": first["next_cursor"]}
    )
    assert is_error
    assert "different search" in text


async def test_invalid_input_is_a_tool_error():
    is_error, text = await call(
        server_with(FakeOps([])), "ops_search_ipc", {"ipc": ["leather"], **ARGS}
    )
    assert is_error
    assert text.startswith("invalid_query")


async def test_applicant_watch_counts_every_name():
    ops = FakeOps([Doc("100000001", D0, applicants=["陕西科技大学"])])
    _, page = await call(
        server_with(ops), "ops_search_applicant", {"names": ["陕西科技大学", "辜海彬"], **ARGS}
    )
    assert page["hits_per_name"] == {"陕西科技大学": 1, "辜海彬": 0}
    assert page["records"][0]["matched_names"] == {"陕西科技大学": "exact"}


async def test_missing_credentials():
    s = make_settings(ops_consumer_key=None, ops_consumer_secret=None)
    server = create_server(s, services=Services(s, client=FakeOps([])))
    is_error, text = await call(server, "ops_search_ipc", {"ipc": ["C14C"], **ARGS})
    assert is_error and text.startswith("credentials_missing")
    is_error, status = await call(server, "ops_status")
    assert not is_error
    assert status["credentials_configured"] is False
    assert status["ops"] is None


async def test_status_without_any_ops_call():
    ops = FakeOps([])
    is_error, status = await call(server_with(ops), "ops_status")
    assert not is_error
    assert status["credentials_ok"] is None
    assert status["cursor_secret"] == "configured"
    assert status["limits"]["call_budget_s"] == 45
    assert ops.calls == []


async def test_ops_error_is_returned_with_cursor_and_redacted():
    ops = FakeOps(spread(5, D0, 5))
    ops.fail[0] = OpsError(ErrorCode.AUTH_FAILED, f"rejected {KEY}:{SECRET}", retryable=False)
    server = server_with(ops)
    is_error, page = await call(server, "ops_search_ipc", {"ipc": ["C14C"], **ARGS})
    assert not is_error
    assert page["error"]["code"] == "auth_failed"
    assert page["next_cursor"]
    dumped = json.dumps(page, ensure_ascii=False)
    assert KEY not in dumped and SECRET not in dumped
    _, status = await call(server, "ops_status")
    assert status["credentials_ok"] is False


async def test_unexpected_exception_is_masked():
    ops = FakeOps(spread(5, D0, 5))
    ops.fail[0] = RuntimeError(f"stack detail {SECRET}")
    is_error, text = await call(server_with(ops), "ops_search_ipc", {"ipc": ["C14C"], **ARGS})
    assert is_error
    assert text.startswith("unexpected")
    assert SECRET not in text and "stack detail" not in text


@pytest.mark.parametrize("tool", ["ops_search_inventor", "ops_search_fulltext"])
async def test_other_tools_run(tool):
    ops = FakeOps([Doc("100000001", D0, inventors=["石文娇"], text="leather")])
    args = {"names": ["石文娇"]} if tool == "ops_search_inventor" else {"text": "leather"}
    is_error, page = await call(server_with(ops), tool, {**args, **ARGS})
    assert not is_error
    assert page["returned"] == 1
