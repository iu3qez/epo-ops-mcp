import asyncio
from urllib.parse import unquote

import httpx
import pytest

from epo_ops_mcp.client import BudgetExhausted, OpsClient, encode_query
from epo_ops_mcp.errors import ErrorCode, OpsError
from tests.conftest import make_settings

SEARCH_URL = "https://ops.epo.org/3.2/rest-services/published-data/search/biblio"
GREEN30 = "idle (retrieval=green:200, search=green:30, other=green:1000)"
RESULT = {"ops:world-patent-data": {"ops:biblio-search": {"@total-result-count": "3"}}}


def xml_error(code: str, message: str = "boom") -> str:
    return (
        '<?xml version="1.0"?><fault xmlns="http://ops.epo.org">'
        f"<code>{code}</code><message>{message}</message></fault>"
    )


def ok(throttle: str = GREEN30, **headers) -> httpx.Response:
    return httpx.Response(200, json=RESULT, headers={"X-Throttling-Control": throttle, **headers})


class Ops:
    """Fake OPS: token endpoint always succeeds; search replies come from a script."""

    def __init__(self, *search_replies) -> None:
        self.replies = list(search_replies)
        self.searches: list[httpx.Request] = []
        self.tokens = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/accesstoken"):
            self.tokens += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{self.tokens:08d}", "expires_in": "1199"}
            )
        self.searches.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def ranges(self) -> list[str]:
        return [r.headers["X-OPS-Range"] for r in self.searches]


def client(ops, clock, **settings) -> OpsClient:
    return OpsClient(
        make_settings(**settings),
        transport=httpx.MockTransport(ops),
        clock=clock,
        sleep=clock.sleep,
        rng=lambda: 0.5,
    )


def test_encode_query_percent_encodes_utf8():
    body = encode_query('pa="辜海彬" and pd within "20260101 20260131"')
    assert body.startswith(b"q=")
    assert b" " not in body and b'"' not in body and b"=" not in body[2:]
    assert unquote(body[2:].decode(), encoding="utf-8") == (
        'pa="辜海彬" and pd within "20260101 20260131"'
    )


async def test_request_shape_and_page(clock):
    ops = Ops(ok())
    c = client(ops, clock)
    page = await c.search_biblio("ic=C14C", 1, 100)
    (req,) = ops.searches
    assert req.method == "POST"
    assert str(req.url) == SEARCH_URL
    assert req.headers["Authorization"] == "Bearer tok-00000001"
    assert req.headers["Content-Type"] == "text/plain"
    assert req.headers["Accept"] == "application/json"
    assert req.headers["X-OPS-Range"] == "1-100"
    assert req.content == b"q=ic%3DC14C"
    assert page.data == RESULT
    assert (page.begin, page.end) == (1, 100)
    assert page.nbytes > 0
    assert page.no_results is False


async def test_range_is_capped_and_validated(clock):
    ops = Ops(ok())
    c = client(ops, clock)
    await c.search_biblio("ic=C14C", 101, 400)
    assert ops.ranges == ["101-200"]
    with pytest.raises(ValueError):
        await c.search_biblio("ic=C14C", 0, 10)


async def test_no_results_is_an_empty_page(clock):
    ops = Ops(httpx.Response(404, text=xml_error("SERVER.EntityNotFound", "No results found")))
    page = await client(ops, clock).search_biblio('pa="辜海彬"', 1, 100)
    assert page.no_results is True
    assert page.data is None


async def test_invalid_token_refreshes_once_then_succeeds(clock):
    ops = Ops(
        httpx.Response(400, text=xml_error("CLIENT.InvalidAccessToken", "invalid_access_token")),
        ok(),
    )
    c = client(ops, clock)
    page = await c.search_biblio("ic=C14C", 1, 10)
    assert page.data == RESULT
    assert ops.tokens == 2
    assert [r.headers["Authorization"] for r in ops.searches] == [
        "Bearer tok-00000001",
        "Bearer tok-00000002",
    ]


async def test_invalid_token_twice_gives_up_without_loop(clock):
    ops = Ops(
        httpx.Response(400, text=xml_error("CLIENT.InvalidAccessToken", "invalid_access_token"))
    )
    with pytest.raises(OpsError) as exc:
        await client(ops, clock).search_biblio("ic=C14C", 1, 10)
    assert exc.value.code is ErrorCode.TOKEN_INVALID
    assert len(ops.searches) == 2
    assert ops.tokens == 2


async def test_bad_credentials_never_reach_search(clock):
    def handler(request):
        return httpx.Response(401, text='{"error":"invalid_client"}')

    c = OpsClient(
        make_settings(), transport=httpx.MockTransport(handler), clock=clock, sleep=clock.sleep
    )
    with pytest.raises(OpsError) as exc:
        await c.search_biblio("ic=C14C", 1, 10)
    assert exc.value.code is ErrorCode.AUTH_FAILED
    assert clock.sleeps == []


async def test_robot_detected_backs_off_then_gives_up(clock):
    throttled = httpx.Response(
        403,
        text=xml_error("CLIENT.RobotDetected", "Recognized robot"),
        headers={"Retry-After": "1500"},
    )
    ops = Ops(throttled)
    c = client(ops, clock, ops_max_retries=5)
    with pytest.raises(OpsError) as exc:
        await c.search_biblio("ic=C14C", 1, 10)
    assert exc.value.code is ErrorCode.THROTTLED
    assert len(ops.searches) == 6  # first try + 5 retries
    # rng=0.5 -> 0.75 x ceiling; Retry-After (1.5 s) is a floor.
    assert clock.sleeps == pytest.approx([1.5, 1.5, 3.0, 6.0, 12.0])
    assert c.stats["retries"] == 5


async def test_robot_detected_recovers(clock):
    throttled = httpx.Response(403, text=xml_error("CLIENT.RobotDetected"))
    ops = Ops(throttled, throttled, ok())
    page = await client(ops, clock).search_biblio("ic=C14C", 1, 10)
    assert page.data == RESULT
    assert len(ops.searches) == 3


async def test_backoff_has_jitter():
    c = OpsClient(make_settings(), transport=httpx.MockTransport(Ops(ok())), rng=lambda: 0.0)
    low = c._backoff(3, None)
    c._rng = lambda: 1.0
    high = c._backoff(3, None)
    assert (low, high) == (4.0, 8.0)
    assert c._backoff(20, None) <= 30.0  # capped


async def test_limited_server_resources_halves_range(clock):
    busy = httpx.Response(503, text=xml_error("SERVER.LimitedServerResources"))
    ops = Ops(busy, busy, ok())
    c = client(ops, clock)
    page = await c.search_biblio("ic=C14C", 101, 200)
    assert ops.ranges == ["101-200", "101-150", "101-125"]
    assert (page.begin, page.end) == (101, 125)
    assert c.stats["range_halvings"] == 2


async def test_limited_server_resources_at_size_one_is_final(clock):
    ops = Ops(httpx.Response(503, text=xml_error("SERVER.LimitedServerResources")))
    with pytest.raises(OpsError) as exc:
        await client(ops, clock).search_biblio("ic=C14C", 1, 2)
    assert exc.value.code is ErrorCode.RANGE_TOO_LARGE
    assert ops.ranges == ["1-2", "1-1"]


@pytest.mark.parametrize(
    ("reason", "retryable"),
    [("RegisteredQuotaPerWeek", False), ("IndividualQuotaPerHour", True)],
)
async def test_quota_is_immediate(clock, reason, retryable):
    ops = Ops(
        httpx.Response(
            403, text="<error><code>403</code></error>", headers={"X-Rejection-Reason": reason}
        )
    )
    with pytest.raises(OpsError) as exc:
        await client(ops, clock).search_biblio("ic=C14C", 1, 10)
    assert exc.value.code is ErrorCode.QUOTA_EXCEEDED
    assert exc.value.retryable is retryable
    assert len(ops.searches) == 1
    assert clock.sleeps == []


async def test_invalid_query_is_final(clock):
    ops = Ops(httpx.Response(400, text=xml_error("CLIENT.CQL", "bad syntax")))
    with pytest.raises(OpsError) as exc:
        await client(ops, clock).search_biblio("ic==", 1, 10)
    assert exc.value.code is ErrorCode.INVALID_QUERY
    assert len(ops.searches) == 1


async def test_network_error_retries(clock):
    ops = Ops(httpx.ConnectError("reset"), ok())
    page = await client(ops, clock).search_biblio("ic=C14C", 1, 10)
    assert page.data == RESULT
    assert len(ops.searches) == 2


async def test_paces_on_throttling_header(clock):
    ops = Ops(ok(GREEN30))
    c = client(ops, clock, ops_throttle_margin=0.2)
    await c.search_biblio("ic=C14C", 1, 100)
    await c.search_biblio("ic=C14C", 101, 200)
    await c.search_biblio("ic=C14C", 201, 300)
    assert clock.sleeps == pytest.approx([2.4, 2.4])


async def test_black_state_pauses_next_request(clock):
    ops = Ops(ok("overloaded (search=black:0)", **{"Retry-After": "20000"}), ok())
    c = client(ops, clock)
    await c.search_biblio("ic=C14C", 1, 10)
    await c.search_biblio("ic=C14C", 11, 20)
    assert clock.sleeps == pytest.approx([20.0])


async def test_budget_exhausted_before_waiting(clock):
    ops = Ops(ok("overloaded (search=black:0)", **{"Retry-After": "60000"}))
    c = client(ops, clock)
    await c.search_biblio("ic=C14C", 1, 10)
    with pytest.raises(BudgetExhausted) as exc:
        await c.search_biblio("ic=C14C", 11, 20, deadline=clock() + 30)
    assert exc.value.wait_s == pytest.approx(60.0)
    assert len(ops.searches) == 1
    assert clock.sleeps == []


async def test_budget_exhausted_during_backoff_carries_last_error(clock):
    ops = Ops(
        httpx.Response(
            403, text=xml_error("CLIENT.RobotDetected"), headers={"Retry-After": "60000"}
        )
    )
    with pytest.raises(BudgetExhausted) as exc:
        await client(ops, clock).search_biblio("ic=C14C", 1, 10, deadline=clock() + 10)
    assert exc.value.last_error is not None
    assert exc.value.last_error.code is ErrorCode.THROTTLED


async def test_one_request_in_flight(clock):
    in_flight = 0
    peak = 0

    async def handler(request):
        nonlocal in_flight, peak
        if request.url.path.endswith("/auth/accesstoken"):
            return httpx.Response(200, json={"access_token": "tok-XXXXXXXX", "expires_in": "1199"})
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return httpx.Response(200, json=RESULT)

    c = OpsClient(make_settings(), transport=httpx.MockTransport(handler))
    await asyncio.gather(*(c.search_biblio("ic=C14C", i * 10 + 1, i * 10 + 10) for i in range(5)))
    assert peak == 1


async def test_quota_headers_and_status(clock):
    ops = Ops(
        ok(**{"X-IndividualQuotaPerHour-Used": "3006", "X-RegisteredQuotaPerWeek-Used": "900006"})
    )
    c = client(ops, clock)
    await c.search_biblio("ic=C14C", 1, 10)
    st = c.status()
    assert st["quota"] == {"individual_per_hour_bytes": 3006, "registered_per_week_bytes": 900006}
    assert st["stats"]["requests"] == 1
    assert st["throttle"]["limit_per_min"] == 30
    assert st["has_token"] is True
    assert st["last_error"] is None


async def test_non_json_200_is_unexpected(clock):
    ops = Ops(httpx.Response(200, text="<html>proxy</html>", headers={"Content-Type": "text/html"}))
    with pytest.raises(OpsError) as exc:
        await client(ops, clock).search_biblio("ic=C14C", 1, 10)
    assert exc.value.code is ErrorCode.UNEXPECTED
