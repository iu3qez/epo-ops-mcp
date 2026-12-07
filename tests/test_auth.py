import asyncio
import base64
import json

import httpx
import pytest

from epo_ops_mcp.auth import TokenManager
from epo_ops_mcp.errors import ErrorCode, OpsError
from epo_ops_mcp.logs import REDACTED, redact
from tests.conftest import KEY, SECRET, make_settings

TOKEN_URL = "https://ops.epo.org/3.2/auth/accesstoken"


def token_response(token: str, expires_in: str = "1199") -> httpx.Response:
    return httpx.Response(
        200, json={"access_token": token, "expires_in": expires_in, "token_type": "Bearer"}
    )


class TokenServer:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


def manager(server, clock, **settings) -> TokenManager:
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return TokenManager(make_settings(**settings), http, clock=clock)


async def test_request_shape(clock):
    server = TokenServer(token_response("tok-AAAAAAAA"))
    tm = manager(server, clock)
    assert await tm.get_token() == "tok-AAAAAAAA"
    (req,) = server.requests
    assert req.method == "POST"
    assert str(req.url) == TOKEN_URL
    expected = base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()
    assert req.headers["Authorization"] == f"Basic {expected}"
    assert req.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert req.content == b"grant_type=client_credentials"


async def test_token_is_cached(clock):
    server = TokenServer(token_response("tok-AAAAAAAA"))
    tm = manager(server, clock)
    await tm.get_token()
    clock.advance(600)
    await tm.get_token()
    assert len(server.requests) == 1


async def test_refreshes_before_expiry(clock):
    server = TokenServer(token_response("tok-AAAAAAAA"), token_response("tok-BBBBBBBB"))
    tm = manager(server, clock, ops_token_refresh_margin_s=120)
    assert await tm.get_token() == "tok-AAAAAAAA"
    clock.advance(1199 - 120 - 1)
    assert await tm.get_token() == "tok-AAAAAAAA"
    clock.advance(2)  # inside the margin, still well before OPS expires it
    assert await tm.get_token() == "tok-BBBBBBBB"
    assert len(server.requests) == 2


async def test_invalidate_forces_refresh(clock):
    server = TokenServer(token_response("tok-AAAAAAAA"), token_response("tok-BBBBBBBB"))
    tm = manager(server, clock)
    old = await tm.get_token()
    tm.invalidate("some-other-token")  # stale invalidation: ignored
    assert await tm.get_token() == old
    tm.invalidate(old)
    assert await tm.get_token() == "tok-BBBBBBBB"


async def test_bad_credentials_fail_once_without_loop(clock):
    body = json.dumps({"error": "invalid_client", "error_description": "ClientId is Invalid"})
    server = TokenServer(httpx.Response(401, content=body))
    tm = manager(server, clock)
    for _ in range(2):
        with pytest.raises(OpsError) as exc:
            await tm.get_token()
        assert exc.value.code is ErrorCode.AUTH_FAILED
        assert exc.value.retryable is False
    # One request per call: no internal retry loop on bad credentials.
    assert len(server.requests) == 2


async def test_missing_credentials_never_call_ops(clock):
    server = TokenServer(token_response("x"))
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    tm = TokenManager(make_settings(ops_consumer_key=None, ops_consumer_secret=None), http)
    with pytest.raises(OpsError) as exc:
        await tm.get_token()
    assert exc.value.code is ErrorCode.CREDENTIALS_MISSING
    assert server.requests == []


async def test_network_error_is_classified(clock):
    def boom(request):
        raise httpx.ConnectError("connection refused")

    tm = manager(boom, clock)
    with pytest.raises(OpsError) as exc:
        await tm.get_token()
    assert exc.value.code is ErrorCode.NETWORK
    assert exc.value.retryable is True


async def test_token_without_access_token_is_unexpected(clock):
    tm = manager(TokenServer(httpx.Response(200, json={"status": "approved"})), clock)
    with pytest.raises(OpsError) as exc:
        await tm.get_token()
    assert exc.value.code is ErrorCode.UNEXPECTED


async def test_token_and_secrets_are_registered_for_redaction(clock):
    tm = manager(TokenServer(token_response("tok-SECRETVALUE")), clock)
    token = await tm.get_token()
    assert redact(f"bearer was {token}") == f"bearer was {REDACTED}"
    assert KEY not in redact(f"key={KEY}")
    assert SECRET not in redact(f"secret={SECRET}")


async def test_concurrent_callers_share_one_refresh(clock):
    calls = 0

    async def slow(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return token_response("tok-AAAAAAAA")

    tm = manager(slow, clock)
    tokens = await asyncio.gather(*(tm.get_token() for _ in range(5)))
    assert set(tokens) == {"tok-AAAAAAAA"}
    assert calls == 1


async def test_status(clock):
    tm = manager(TokenServer(token_response("tok-AAAAAAAA")), clock)
    assert tm.status()["has_token"] is False
    await tm.get_token()
    st = tm.status()
    assert st["has_token"] is True
    assert st["token_expires_in_s"] == pytest.approx(1199 - 120)
    assert st["token_refreshes"] == 1
