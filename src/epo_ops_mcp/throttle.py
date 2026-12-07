"""Self-throttling on the OPS `X-Throttling-Control` header.

Header shape (OPS Reference Guide v1.3.21, p.44-46):

    X-Throttling-Control: busy (retrieval=green:100, search=yellow:15, ...)

`N` after the colour is the number of requests allowed per 60 s window for
that service in the current system state. `black:0` means suspended; the
`Retry-After` header then says for how long, in **milliseconds**.

OPS runs many instances behind a load balancer that do not share state, so the
guide asks clients to moderate "according to the most negative response data
received" in the last 60 s. We therefore keep every observation for one window
and pace on the smallest limit seen.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

WINDOW_S = 60.0
# Used when a service is black but OPS sent no Retry-After: wait out a full window.
DEFAULT_BLACK_PAUSE_S = WINDOW_S

COLORS = ("green", "yellow", "red", "black")

_HEADER_RE = re.compile(r"^\s*(?P<state>[\w-]+)\s*\((?P<services>[^)]*)\)")
_SERVICE_RE = re.compile(r"(?P<name>[\w-]+)\s*=\s*(?P<color>[a-z]+)\s*:\s*(?P<limit>\d+)", re.I)


@dataclass(frozen=True)
class ServiceState:
    color: str
    limit: int


@dataclass(frozen=True)
class ThrottleState:
    system: str  # idle | busy | overloaded
    services: dict[str, ServiceState]

    def service(self, name: str) -> ServiceState | None:
        return self.services.get(name)


def parse_throttling(header: str | None) -> ThrottleState | None:
    """Parse an `X-Throttling-Control` value. Returns None if it is absent or garbled."""
    if not header:
        return None
    match = _HEADER_RE.match(header)
    if not match:
        return None
    services: dict[str, ServiceState] = {}
    for item in _SERVICE_RE.finditer(match.group("services")):
        color = item.group("color").lower()
        if color not in COLORS:
            continue
        services[item.group("name").lower()] = ServiceState(color, int(item.group("limit")))
    if not services:
        return None
    return ThrottleState(match.group("state").lower(), services)


def parse_retry_after_ms(value: str | None) -> float | None:
    """`Retry-After` on OPS throttling is in milliseconds; returns seconds."""
    if not value:
        return None
    try:
        number = float(value.strip())
    except ValueError:
        return None
    return number / 1000.0 if number >= 0 else None


Clock = Callable[[], float]


class Throttle:
    """Paces requests to one OPS service (default: `search`).

    Not concurrency-safe by itself: the client serialises requests with a lock
    and calls `delay()` / `mark_sent()` while holding it.
    """

    def __init__(
        self,
        service: str = "search",
        *,
        margin: float = 0.2,
        clock: Clock = time.monotonic,
    ) -> None:
        self.service = service
        self.margin = margin
        self._clock = clock
        self._observations: deque[tuple[float, int]] = deque()  # (time, limit)
        self._last_sent: float | None = None
        self._blocked_until = 0.0
        self.last_state: ThrottleState | None = None
        self.last_header: str | None = None

    # -- observations ---------------------------------------------------------

    def observe(self, header: str | None, retry_after: str | None = None) -> None:
        """Record the throttling header of a response (any status)."""
        state = parse_throttling(header)
        if state is None:
            return
        self.last_header = header
        self.last_state = state
        svc = state.service(self.service)
        if svc is None:
            return
        now = self._clock()
        if svc.color == "black" or svc.limit <= 0:
            pause = parse_retry_after_ms(retry_after)
            self.block_for(DEFAULT_BLACK_PAUSE_S if pause is None else pause)
            return
        self._observations.append((now, svc.limit))
        self._prune(now)

    def block_for(self, seconds: float) -> None:
        """Suspend sending for `seconds` from now (black state, RobotDetected backoff)."""
        self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, seconds))

    def _prune(self, now: float) -> None:
        while self._observations and now - self._observations[0][0] > WINDOW_S:
            self._observations.popleft()

    # -- pacing ---------------------------------------------------------------

    def effective_limit(self) -> int | None:
        """Most restrictive request limit seen in the last window, if any."""
        self._prune(self._clock())
        if not self._observations:
            return None
        return min(limit for _, limit in self._observations)

    def interval_s(self) -> float:
        """Minimum spacing between two requests: 60/N x (1 + margin)."""
        limit = self.effective_limit()
        if limit is None:
            return 0.0
        return WINDOW_S / limit * (1.0 + self.margin)

    def delay(self) -> float:
        """Seconds to wait before the next request may be sent."""
        now = self._clock()
        ready = self._blocked_until
        if self._last_sent is not None:
            ready = max(ready, self._last_sent + self.interval_s())
        return max(0.0, ready - now)

    def mark_sent(self) -> None:
        self._last_sent = self._clock()

    def snapshot(self) -> dict[str, object]:
        """State for `ops_status`."""
        state = self.last_state
        svc = state.service(self.service) if state else None
        return {
            "raw": self.last_header,
            "system_state": state.system if state else None,
            "service": self.service,
            "color": svc.color if svc else None,
            "limit_per_min": svc.limit if svc else None,
            "effective_limit_per_min": self.effective_limit(),
            "blocked_for_s": round(max(0.0, self._blocked_until - self._clock()), 3),
        }
