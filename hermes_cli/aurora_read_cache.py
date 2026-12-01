"""Thread-safe single-flight + short-TTL LRU cache for Aurora control-plane reads.

Coalesces concurrent identical in-flight HTTP reads into one control-plane request,
reuses completed results for a short TTL, and fences cache population with a
monotonic invalidation generation so an in-flight read started before a write can
never repopulate stale pre-write data.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import threading
import time
from typing import Any, Callable, Hashable, Optional


class _InFlight:
    __slots__ = ("done", "error", "gen", "value")

    def __init__(self, gen: int) -> None:
        self.gen = gen
        self.done = threading.Event()
        self.value: Any = None
        self.error: Optional[BaseException] = None


class SingleFlightTTLCache:
    """Coalesce identical reads and cache immutable payloads for ``ttl_s`` seconds."""

    def __init__(
        self,
        *,
        max_entries: int = 256,
        follow_timeout_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.follow_timeout_s = float(follow_timeout_s)
        self.clock = clock
        self._lock = threading.Lock()
        self._done: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._flights: dict[Hashable, _InFlight] = {}
        self._generation = 0

    def get_or_fetch(
        self,
        key: Hashable,
        fetcher: Callable[[], Any],
        *,
        ttl_s: float,
        should_cache: Callable[[Any], bool] = lambda _v: True,
    ) -> Any:
        """Return a cached value, join an in-flight fetch, or execute ``fetcher()``."""
        if ttl_s <= 0:
            return fetcher()

        with self._lock:
            now = self.clock()
            hit = self._done.get(key)
            if hit is not None:
                fetched_at, payload = hit
                if (now - fetched_at) < ttl_s:
                    self._done.move_to_end(key)
                    return payload
                del self._done[key]

            flight = self._flights.get(key)
            if flight is not None and flight.gen == self._generation:
                leader = False
            else:
                flight = _InFlight(self._generation)
                self._flights[key] = flight
                leader = True

        if not leader:
            if flight.done.wait(self.follow_timeout_s):
                if flight.error is not None:
                    raise flight.error
                return flight.value
            return fetcher()

        t0 = self.clock()
        try:
            value = fetcher()
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._flights.get(key) is flight:
                    del self._flights[key]
                if (
                    flight.error is None
                    and self._generation == flight.gen
                    and should_cache(flight.value)
                ):
                    now_done = self.clock()
                    expired = [k for k, (ts, _val) in self._done.items() if (now_done - ts) >= ttl_s]
                    for old_key in expired:
                        del self._done[old_key]
                    self._done[key] = (t0, flight.value)
                    self._done.move_to_end(key)
                    while len(self._done) > self.max_entries:
                        self._done.popitem(last=False)
            flight.done.set()

    def invalidate(self, predicate: Optional[Callable[[Hashable], bool]] = None) -> None:
        """Bump generation and evict matching cached entries (or all when predicate is None)."""
        with self._lock:
            self._generation += 1
            if predicate is None:
                self._done.clear()
                return
            for k in [key for key in self._done if predicate(key)]:
                del self._done[k]


def encode_json_bytes(data: Any) -> bytes:
    """Serialize *data* into immutable UTF-8 JSON bytes for isolated cache reads."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_json_bytes(raw: bytes) -> Any:
    """Decode cached UTF-8 JSON bytes into fresh isolated Python objects."""
    return json.loads(raw.decode("utf-8"))
