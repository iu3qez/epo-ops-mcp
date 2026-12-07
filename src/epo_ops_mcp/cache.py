"""In-memory LRU cache with a TTL, for parsed OPS search pages.

Keyed by (CQL, begin, end) of the page as *requested*, so it is independent of
`include_abstract`, of the cursor and of the char budget: re-running a query
with abstracts, or resuming a cursor, replays pages without touching OPS
(brainstorm D1/D2). Records are stored complete, abstracts included.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Any


class TTLCache:
    def __init__(
        self, maxsize: int, ttl_s: float, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.maxsize = maxsize
        self.ttl_s = ttl_s
        self._clock = clock
        self._data: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> Any | None:
        item = self._data.get(key)
        if item is None:
            self.misses += 1
            return None
        expires, value = item
        if self._clock() >= expires:
            del self._data[key]
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return value

    def __contains__(self, key: Hashable) -> bool:
        """Fresh entry present? Does not touch LRU order or hit/miss stats."""
        item = self._data.get(key)
        return item is not None and self._clock() < item[0]

    def set(self, key: Hashable, value: Any) -> None:
        if self.maxsize <= 0 or self.ttl_s <= 0:
            return
        self._data[key] = (self._clock() + self.ttl_s, value)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        now = self._clock()
        for key in [k for k, (exp, _) in self._data.items() if now >= exp]:
            del self._data[key]
        return len(self._data)

    def stats(self) -> dict[str, int]:
        return {"entries": len(self), "hits": self.hits, "misses": self.misses}
