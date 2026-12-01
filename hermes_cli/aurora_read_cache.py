"""Thread-safe single-flight + short-TTL LRU cache for Aurora control-plane reads.

Coalesces concurrent identical in-flight HTTP reads into one control-plane request,
reuses completed results for a short TTL, and fences cache population with a
monotonic invalidation generation so an in-flight read started before a write can
never repopulate stale pre-write data.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import functools
import json
import threading
import time
from typing import Any, Callable, Hashable, Iterator, Optional


_POLLER_READS: ContextVar[bool] = ContextVar("aurora_poller_reads", default=False)


@contextmanager
def poller_reads() -> Iterator[None]:
    """Opt display pollers into the shared TTL read caches.

    Reads outside this context always hit the control plane: fences,
    read-modify-write and CAS callers must never see another process's
    stale state. Only panel / change-watcher poll loops enter it.
    """
    token = _POLLER_READS.set(True)
    try:
        yield
    finally:
        _POLLER_READS.reset(token)


def poller_reads_active() -> bool:
    return _POLLER_READS.get()


def poller_read_scope(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Decorate a display-poller entry point so its Aurora reads use the caches."""

    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        with poller_reads():
            return fn(*args, **kwargs)

    return _wrapped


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


class BoundedTTLCache:
    """Thread-safe bounded LRU TTL cache with monotonic generation fencing.

    Designed for negative caching (e.g., definitive HTTP 404 responses) where
    entries expire after a short TTL, remain strictly memory-bounded via LRU
    eviction, and cannot be repopulated by stale pre-write in-flight reads.
    """

    def __init__(
        self,
        *,
        max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._generation = 0

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, key: Hashable) -> tuple[bool, Any]:
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return False, None
            expires_at, value = hit
            if self.clock() < expires_at:
                self._entries.move_to_end(key)
                return True, value
            del self._entries[key]
            return False, None

    def put(
        self,
        key: Hashable,
        value: Any,
        *,
        ttl_s: float,
        expected_gen: Optional[int] = None,
    ) -> bool:
        if ttl_s <= 0:
            return False
        with self._lock:
            if expected_gen is not None and self._generation != expected_gen:
                return False
            now = self.clock()
            if len(self._entries) >= self.max_entries:
                expired = [k for k, (exp, _v) in self._entries.items() if now >= exp]
                for old_key in expired:
                    del self._entries[old_key]
            self._entries[key] = (now + ttl_s, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return True

    def invalidate(self, predicate: Optional[Callable[[Hashable], bool]] = None) -> None:
        with self._lock:
            self._generation += 1
            if predicate is None:
                self._entries.clear()
                return
            for k in [key for key in self._entries if predicate(key)]:
                del self._entries[k]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def encode_json_bytes(data: Any) -> bytes:
    """Serialize *data* into immutable UTF-8 JSON bytes for isolated cache reads."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_json_bytes(raw: bytes) -> Any:
    """Decode cached UTF-8 JSON bytes into fresh isolated Python objects."""
    return json.loads(raw.decode("utf-8"))
