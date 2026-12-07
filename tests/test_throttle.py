import pytest

from epo_ops_mcp.throttle import Throttle, parse_retry_after_ms, parse_throttling

SAMPLE = (
    "idle (retrieval=green:200, search=yellow:20, inpadoc=red:30, images=green:200, "
    "other=green:1000)"
)


def hdr(state: str, color: str, limit: int) -> str:
    return f"{state} (retrieval=green:200, search={color}:{limit}, other=green:1000)"


def test_parse_guide_example():
    st = parse_throttling(SAMPLE)
    assert st is not None
    assert st.system == "idle"
    assert st.service("search").color == "yellow"
    assert st.service("search").limit == 20
    assert st.service("inpadoc").color == "red"
    assert set(st.services) == {"retrieval", "search", "inpadoc", "images", "other"}


@pytest.mark.parametrize("state", ["idle", "busy", "overloaded"])
@pytest.mark.parametrize("color", ["green", "yellow", "red", "black"])
def test_parse_every_state_and_color(state, color):
    st = parse_throttling(hdr(state, color, 7))
    assert st.system == state
    assert st.service("search").color == color
    assert st.service("search").limit == 7


def test_parse_tolerates_case_and_line_folding():
    st = parse_throttling("BUSY (retrieval=Green:100,\n search=RED:15 )")
    assert st.system == "busy"
    assert st.service("search").color == "red"


@pytest.mark.parametrize("value", [None, "", "garbage", "idle ()", "idle (search=purple:5)"])
def test_parse_garbled_is_none(value):
    assert parse_throttling(value) is None


def test_retry_after_is_milliseconds():
    assert parse_retry_after_ms("60000") == 60.0
    assert parse_retry_after_ms("1500") == 1.5
    assert parse_retry_after_ms("soon") is None
    assert parse_retry_after_ms("-5") is None


def test_no_observation_no_delay(clock):
    t = Throttle(clock=clock)
    assert t.delay() == 0.0
    t.mark_sent()
    assert t.delay() == 0.0


def test_interval_is_60_over_n_plus_margin(clock):
    t = Throttle(margin=0.2, clock=clock)
    t.observe(hdr("idle", "green", 30))
    t.mark_sent()
    assert t.interval_s() == pytest.approx(2.4)
    assert t.delay() == pytest.approx(2.4)
    clock.advance(1.0)
    assert t.delay() == pytest.approx(1.4)


def test_state_change_mid_sequence_uses_most_restrictive(clock):
    t = Throttle(margin=0.0, clock=clock)
    t.observe(hdr("idle", "green", 30))
    clock.advance(1)
    t.observe(hdr("overloaded", "green", 5))  # another OPS instance struggling
    clock.advance(1)
    t.observe(hdr("idle", "green", 30))
    assert t.effective_limit() == 5
    assert t.interval_s() == pytest.approx(12.0)
    # Once the restrictive observation leaves the 60 s window, pace relaxes.
    clock.advance(59.5)
    assert t.effective_limit() == 30


def test_black_blocks_for_retry_after_ms(clock):
    t = Throttle(clock=clock)
    t.observe(hdr("overloaded", "black", 0), retry_after="60000")
    assert t.delay() == pytest.approx(60.0)
    clock.advance(45)
    assert t.delay() == pytest.approx(15.0)


def test_black_without_retry_after_waits_a_window(clock):
    t = Throttle(clock=clock)
    t.observe(hdr("busy", "black", 0))
    assert t.delay() == pytest.approx(60.0)


def test_other_services_do_not_affect_search(clock):
    t = Throttle(clock=clock)
    t.observe("idle (search=green:30, inpadoc=black:0)", retry_after="60000")
    t.mark_sent()
    assert t.delay() == pytest.approx(2.4)


def test_block_for_never_shortens(clock):
    t = Throttle(clock=clock)
    t.block_for(10)
    t.block_for(2)
    assert t.delay() == pytest.approx(10)


def test_snapshot(clock):
    t = Throttle(clock=clock)
    t.observe(SAMPLE)
    snap = t.snapshot()
    assert snap["system_state"] == "idle"
    assert snap["color"] == "yellow"
    assert snap["limit_per_min"] == 20
    assert snap["blocked_for_s"] == 0.0
