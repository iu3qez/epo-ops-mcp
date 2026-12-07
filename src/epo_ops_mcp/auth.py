"""OPS OAuth (client-credentials) token handling.

`POST {base}/auth/accesstoken` with HTTP Basic `key:secret` and the form body
`grant_type=client_credentials` returns a bearer token valid ~20 min
(`expires_in` is a *string*, e.g. "1199"). We cache it and renew it
`ops_token_refresh_margin_s` before expiry; the client calls `invalidate()`
when OPS rejects a token early, and retries once.

Bad credentials raise `OpsError(AUTH_FAILED, retryable=False)`: the client
never loops on them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import httpx

from epo_ops_mcp.config import Settings
from epo_ops_mcp.errors import ErrorCode, OpsError, classify
from epo_ops_mcp.logs import REDACTOR, log_event

log = logging.getLogger(__name__)

DEFAULT_EXPIRES_IN_S = 1199.0
# Never treat a token as fresh for less than this, whatever expires_in/margin say.
MIN_TOKEN_LIFETIME_S = 30.0


class TokenManager:
    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._http = http
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self.refresh_count = 0
        REDACTOR.add_secret(*settings.secret_values())

    @property
    def url(self) -> str:
        return f"{self._settings.ops_base_url.rstrip('/')}/auth/accesstoken"

    def _fresh(self) -> bool:
        return self._token is not None and self._clock() < self._expires_at

    async def get_token(self) -> str:
        if self._fresh():
            assert self._token is not None
            return self._token
        async with self._lock:
            # Another task may have refreshed while we waited for the lock.
            if not self._fresh():
                await self._refresh()
            assert self._token is not None
            return self._token

    def invalidate(self, token: str | None = None) -> None:
        """Drop the cached token (only if it is still `token`, when given)."""
        if token is None or token == self._token:
            self._token = None
            self._expires_at = 0.0

    def status(self) -> dict[str, object]:
        remaining = self._expires_at - self._clock() if self._token else None
        return {
            "has_token": self._token is not None,
            "token_expires_in_s": round(remaining, 1) if remaining is not None else None,
            "token_refreshes": self.refresh_count,
        }

    async def _refresh(self) -> None:
        s = self._settings
        if not s.has_credentials:
            raise OpsError.credentials_missing()
        assert s.ops_consumer_key is not None and s.ops_consumer_secret is not None
        auth = httpx.BasicAuth(
            s.ops_consumer_key.get_secret_value(), s.ops_consumer_secret.get_secret_value()
        )
        started = self._clock()
        try:
            resp = await self._http.post(
                self.url,
                auth=auth,
                data={"grant_type": "client_credentials"},
                headers={"Accept": "application/json"},
                timeout=s.ops_http_timeout_s,
            )
        except httpx.HTTPError as exc:
            raise OpsError.network(exc) from exc

        if resp.status_code != 200:
            err = classify(resp.status_code, resp.headers, resp.text, token_endpoint=True)
            log_event(log, "token request failed", logging.WARNING, error=str(err))
            raise err

        try:
            payload = resp.json()
            token = str(payload["access_token"])
        except (ValueError, KeyError, TypeError) as exc:
            raise OpsError(
                ErrorCode.UNEXPECTED,
                "token endpoint returned no access_token",
                http_status=resp.status_code,
            ) from exc

        REDACTOR.add_token(token)
        try:
            expires_in = float(payload.get("expires_in", DEFAULT_EXPIRES_IN_S))
        except (TypeError, ValueError):
            expires_in = DEFAULT_EXPIRES_IN_S
        lifetime = max(MIN_TOKEN_LIFETIME_S, expires_in - s.ops_token_refresh_margin_s)
        # Count from when we *asked*: the server's clock started no later than that.
        self._token = token
        self._expires_at = started + lifetime
        self.refresh_count += 1
        log_event(log, "token refreshed", expires_in_s=expires_in, refreshes=self.refresh_count)
