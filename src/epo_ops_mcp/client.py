"""Low-level OPS search client.

One method, `search_biblio(cql, begin, end)`, that turns a CQL query and a
1-based result range into one OPS page, handling everything below the
collector's level:

* bearer token (with one forced refresh when OPS rejects it);
* self-throttling on `X-Throttling-Control`, one request in flight at a time;
* exponential backoff with jitter on throttling, 5xx and network errors;
* halving the range on 503 `SERVER.LimitedServerResources`;
* a time budget: it never *starts waiting* past `deadline`, raising
  `BudgetExhausted` instead so the collector can hand back a cursor.

Quota errors are final here, even the hourly one: waiting up to an hour inside
a tool call is never right.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from epo_ops_mcp import __version__
from epo_ops_mcp.auth import TokenManager
from epo_ops_mcp.config import Settings
from epo_ops_mcp.errors import ErrorCode, OpsError, classify
from epo_ops_mcp.logs import log_event
from epo_ops_mcp.throttle import Throttle

log = logging.getLogger(__name__)

SEARCH_PATH = "/rest-services/published-data/search/biblio"
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
QUOTA_HEADERS = {
    # Cumulative response bytes, not request counts (probe check 6).
    "X-IndividualQuotaPerHour-Used": "individual_per_hour_bytes",
    "X-RegisteredQuotaPerWeek-Used": "registered_per_week_bytes",
    "X-RegisteredPayingQuotaPerWeek-Used": "registered_paying_per_week_bytes",
}
_BACKOFF_CODES = {ErrorCode.THROTTLED, ErrorCode.SERVER_ERROR, ErrorCode.NETWORK}


class BudgetExhausted(Exception):
    """The next request could not start before the deadline."""

    def __init__(self, wait_s: float, last_error: OpsError | None = None) -> None:
        self.wait_s = wait_s
        self.last_error = last_error
        super().__init__(f"time budget exhausted (next request in {wait_s:.1f}s)")


@dataclass(frozen=True)
class SearchPage:
    """One OPS search response. `data` is the parsed JSON, None when OPS found nothing."""

    data: dict[str, Any] | None
    begin: int
    end: int  # the range actually requested: may be smaller than asked after a 503
    nbytes: int
    elapsed_s: float

    @property
    def no_results(self) -> bool:
        return self.data is None


def encode_query(cql: str) -> bytes:
    """Request body for a POST search: `q=` + the percent-encoded CQL (UTF-8)."""
    return ("q=" + quote(cql, safe="")).encode("ascii")


class OpsClient:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._settings = settings
        self._http = http or httpx.AsyncClient(
            transport=transport,
            timeout=settings.ops_http_timeout_s,
            headers={"User-Agent": f"epo-ops-mcp/{__version__}"},
        )
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._lock = asyncio.Lock()
        self.tokens = TokenManager(settings, self._http, clock=clock)
        self.throttle = Throttle(margin=settings.ops_throttle_margin, clock=clock)
        self.quota: dict[str, int] = {}
        self.stats = {"requests": 0, "bytes": 0, "retries": 0, "range_halvings": 0}
        self.last_error: OpsError | None = None

    @property
    def search_url(self) -> str:
        return self._settings.ops_base_url.rstrip("/") + SEARCH_PATH

    async def aclose(self) -> None:
        await self._http.aclose()

    def status(self) -> dict[str, Any]:
        return {
            **self.tokens.status(),
            "throttle": self.throttle.snapshot(),
            "quota": dict(self.quota),
            "stats": dict(self.stats),
            "last_error": self.last_error.to_client() if self.last_error else None,
        }

    # ------------------------------------------------------------------------

    async def search_biblio(
        self, cql: str, begin: int, end: int, *, deadline: float | None = None
    ) -> SearchPage:
        """Fetch results `begin..end` (1-based, inclusive, at most 100) of `cql`.

        Raises OpsError for final failures and BudgetExhausted when `deadline`
        (a `clock()` value) does not leave room for the next attempt.
        """
        if not 1 <= begin <= end:
            raise ValueError(f"bad range {begin}-{end}")
        end = min(end, begin + self._settings.ops_max_range - 1)
        async with self._lock:
            return await self._search_locked(cql, begin, end, deadline)

    async def _search_locked(
        self, cql: str, begin: int, end: int, deadline: float | None
    ) -> SearchPage:
        attempt = 0
        token_refreshed = False
        error: OpsError | None = None
        while True:
            await self._pace(deadline, error)
            token: str | None = None
            started = self._clock()
            try:
                token = await self.tokens.get_token()
                resp = await self._post(token, cql, begin, end)
            except OpsError as exc:
                error = exc
            else:
                nbytes = self._record(resp)
                elapsed = self._clock() - started
                log_event(
                    log,
                    "ops search",
                    status=resp.status_code,
                    range=f"{begin}-{end}",
                    bytes=nbytes,
                    elapsed_s=round(elapsed, 3),
                    throttle=resp.headers.get("X-Throttling-Control"),
                )
                if resp.status_code == 200:
                    self.last_error = None
                    return SearchPage(self._json(resp), begin, end, nbytes, elapsed)
                error = classify(resp.status_code, resp.headers, resp.text)
                if error.code is ErrorCode.NO_RESULTS:
                    self.last_error = None
                    return SearchPage(None, begin, end, nbytes, elapsed)

            self.last_error = error
            log_event(log, "ops error", logging.WARNING, error=str(error), attempt=attempt)

            if error.code is ErrorCode.TOKEN_INVALID and not token_refreshed:
                self.tokens.invalidate(token)
                token_refreshed = True
                continue
            if error.code is ErrorCode.RANGE_TOO_LARGE and end > begin:
                end = begin + (end - begin + 1) // 2 - 1
                self.stats["range_halvings"] += 1
                continue
            if error.code in _BACKOFF_CODES and attempt < self._settings.ops_max_retries:
                self.throttle.block_for(self._backoff(attempt, error.retry_after_s))
                attempt += 1
                self.stats["retries"] += 1
                continue
            raise error

    async def _pace(self, deadline: float | None, last_error: OpsError | None) -> None:
        wait = self.throttle.delay()
        if deadline is not None and self._clock() + wait > deadline:
            raise BudgetExhausted(wait, last_error)
        if wait > 0:
            await self._sleep(wait)

    def _backoff(self, attempt: int, retry_after_s: float | None) -> float:
        # "Equal jitter": half fixed, half random, so the wait never collapses to ~0.
        ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt)
        wait = ceiling / 2 + self._rng() * ceiling / 2
        return max(wait, retry_after_s or 0.0)

    async def _post(self, token: str, cql: str, begin: int, end: int) -> httpx.Response:
        try:
            return await self._http.post(
                self.search_url,
                content=encode_query(cql),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "Content-Type": "text/plain",  # OPS requires exactly this on POST
                    "X-OPS-Range": f"{begin}-{end}",
                },
            )
        except httpx.HTTPError as exc:
            raise OpsError.network(exc) from exc
        finally:
            self.throttle.mark_sent()
            self.stats["requests"] += 1

    def _record(self, resp: httpx.Response) -> int:
        self.throttle.observe(
            resp.headers.get("X-Throttling-Control"), resp.headers.get("Retry-After")
        )
        for header, key in QUOTA_HEADERS.items():
            value = resp.headers.get(header)
            if value is not None and value.strip().isdigit():
                self.quota[key] = int(value)
        nbytes = len(resp.content)
        self.stats["bytes"] += nbytes
        return nbytes

    @staticmethod
    def _json(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as exc:
            raise OpsError(
                ErrorCode.UNEXPECTED,
                f"OPS returned non-JSON content ({resp.headers.get('Content-Type')})",
                http_status=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise OpsError(ErrorCode.UNEXPECTED, "OPS returned a non-object JSON document")
        return data
