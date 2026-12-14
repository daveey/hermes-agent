"""Thread-safe, generation-guarded, bounded-key Stale-While-Revalidate (SWR) cache.

Designed for slow read-only dashboard endpoints that aggregate across profile SQLite
databases or Aurora:
- Fresh hits (``age < fresh_ttl_s``) return immediately from memory.
- Stale hits (``fresh_ttl_s <= age < stale_ttl_s``) return the cached snapshot
  immediately while spawning at most one background daemon thread per key to
  recompute and refresh the entry.
- Cold misses coalesce concurrent callers per key via a refcounted per-key lock
  so thundering herds execute ``fn()`` once without blocking unrelated keys.
- ``invalidate()`` bumps a monotonic generation counter and clears entries so any
  in-flight refresh or cold compute started before the mutation is discarded rather
  than overwriting post-mutation state.
- Retained payloads and keys are bounded by ``max_entries`` and ``max_bytes``.
  Oversized responses are returned normally but never copied into the cache.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Hashable, Iterator, Optional, TypeVar

_log = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(slots=True)
class _CacheEntry:
    value: Any
    stored_at: float
    seq: int = 0
    size_bytes: int = 0


def _retained_size(value: Any, limit: int) -> int:
    """Account for dashboard container graphs, stopping before an oversized copy.

    Count shared objects once and terminate on cycles. Unknown objects are not
    cacheable: their shallow size cannot bound an arbitrary retained object graph.
    """
    pending = [value]
    seen = set()
    size = 0
    while pending:
        item = pending.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        size += sys.getsizeof(item)
        if size > limit:
            return size
        if type(item) is dict:
            pending.extend(item.keys())
            pending.extend(item.values())
        elif type(item) in (list, tuple, set, frozenset):
            pending.extend(item)
        elif type(item) not in (str, bytes, int, float, bool, type(None)):
            return limit + 1
    return size


class SWRCache:
    """Bounded, thread-safe stale-while-revalidate cache with generation guards."""

    def __init__(
        self,
        fresh_ttl_s: float,
        stale_ttl_s: float,
        max_entries: int = 64,
        *,
        max_bytes: int = 16 * 1024 * 1024,
        max_refreshes: int = 4,
        should_cache: Optional[Callable[[Any], bool]] = None,
        copy_values: bool = True,
        clock: Callable[[], float] = time.monotonic,
        name: str = "swr",
    ) -> None:
        if fresh_ttl_s < 0:
            raise ValueError("fresh_ttl_s must be >= 0")
        if stale_ttl_s < fresh_ttl_s:
            raise ValueError("stale_ttl_s must be >= fresh_ttl_s")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")

        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")

        if max_refreshes < 1:
            raise ValueError("max_refreshes must be >= 1")
        self.max_refreshes = int(max_refreshes)
        self.max_bytes = int(max_bytes)
        self._bytes = 0
        self.fresh_ttl_s = float(fresh_ttl_s)
        self.stale_ttl_s = float(stale_ttl_s)
        self.max_entries = int(max_entries)
        self.should_cache = should_cache
        self.copy_values = copy_values
        self._clock = clock
        self.name = name

        self._lock = threading.Lock()
        self._entries: OrderedDict[Hashable, _CacheEntry] = OrderedDict()
        self._refreshing: dict[Hashable, int] = {}
        # key -> [threading.Lock, refcount] so unused locks never accumulate.
        self._key_locks: dict[Hashable, list[Any]] = {}
        self._gen: int = 0
        self._seq: int = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._gen

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _is_disabled(self) -> bool:
        return self.fresh_ttl_s <= 0 and self.stale_ttl_s <= 0

    def _snapshot(self, value: Any) -> Any:
        return copy.deepcopy(value) if self.copy_values else value

    def _drop_locked(self, key: Hashable) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry.size_bytes

    def _store_locked(self, key: Hashable, snapshot: Any, seq: int, size_bytes: int) -> None:
        existing = self._entries.get(key)
        if existing is not None and existing.seq > seq:
            return
        self._drop_locked(key)
        if size_bytes > self.max_bytes:
            return
        self._entries[key] = _CacheEntry(
            value=snapshot, stored_at=self._clock(), seq=seq, size_bytes=size_bytes)
        self._bytes += size_bytes
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries or self._bytes > self.max_bytes:
            self._drop_locked(next(iter(self._entries)))

    def _spawn_refresh(self, key: Hashable, fn: Callable[[], Any], gen: int, seq: int) -> None:
        from agent.memory_provider import spawn_context_thread

        try:
            spawn_context_thread(
                self._refresh_worker,
                args=(key, fn, gen, seq),
                daemon=True,
                name=f"swr-refresh-{self.name}",
            ).start()
        except RuntimeError:
            with self._lock:
                self._refreshing.pop(key, None)
            _log.warning("SWRCache[%s] failed to start refresh thread", self.name, exc_info=True)

    def _refresh_worker(self, key: Hashable, fn: Callable[[], Any], gen: int, seq: int) -> None:
        try:
            value = fn()
            if self.should_cache is None or self.should_cache(value):
                size_bytes = _retained_size((key, value), self.max_bytes)
                snapshot = self._snapshot(value) if size_bytes <= self.max_bytes else None
                if snapshot is not None:
                    size_bytes = _retained_size((key, snapshot), self.max_bytes)
                with self._lock:
                    if self._gen == gen and self._refreshing.get(key) == seq:
                        self._store_locked(key, snapshot, seq, size_bytes)
        except Exception:  # health: allow BLE001 -- background SWR refresh must never crash daemon thread; stale value stays served
            _log.warning(
                "SWRCache[%s] background refresh failed for key=%r",
                self.name,
                key,
                exc_info=True,
            )
        finally:
            with self._lock:
                self._refreshing.pop(key, None)

    def _try_get_cached(self, key: Hashable, fn: Callable[[], T]) -> tuple[bool, Any]:
        spawn_info: Optional[tuple[int, int]] = None
        result: Any = None
        hit = False

        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                age = self._clock() - entry.stored_at
                if age < self.fresh_ttl_s:
                    self._entries.move_to_end(key)
                    result = self._snapshot(entry.value)
                    hit = True
                elif age < self.stale_ttl_s:
                    self._entries.move_to_end(key)
                    result = self._snapshot(entry.value)
                    hit = True
                    if key not in self._refreshing and len(self._refreshing) < self.max_refreshes:
                        self._seq += 1
                        self._refreshing[key] = self._seq
                        spawn_info = (self._gen, self._seq)
                else:
                    self._drop_locked(key)

        if spawn_info is not None:
            self._spawn_refresh(key, fn, spawn_info[0], spawn_info[1])

        return hit, result

    @contextlib.contextmanager
    def _acquire_key_lock(self, key: Hashable) -> Iterator[None]:
        with self._lock:
            slot = self._key_locks.get(key)
            if slot is None:
                slot = [threading.Lock(), 0]
                self._key_locks[key] = slot
            slot[1] += 1
        slot[0].acquire()
        try:
            yield
        finally:
            slot[0].release()
            with self._lock:
                slot[1] -= 1
                if slot[1] <= 0 and self._key_locks.get(key) is slot:
                    self._key_locks.pop(key, None)

    def get_or_compute(self, key: Hashable, fn: Callable[[], T]) -> T:
        """Return a fresh/stale cached value or compute synchronously on a cold miss."""
        if self._is_disabled():
            return fn()

        hit, value = self._try_get_cached(key, fn)
        if hit:
            return value

        with self._acquire_key_lock(key):
            hit, value = self._try_get_cached(key, fn)
            if hit:
                return value

            with self._lock:
                gen = self._gen
                self._seq += 1
                seq = self._seq
                # A newer cold read supersedes an old refresh even if its result
                # cannot be retained. Keep this marker only while the worker lives.
                if key in self._refreshing:
                    self._refreshing[key] = seq

            result = fn()
            if self.should_cache is None or self.should_cache(result):
                try:
                    size_bytes = _retained_size((key, result), self.max_bytes)
                    snapshot = self._snapshot(result) if size_bytes <= self.max_bytes else None
                    if snapshot is not None:
                        size_bytes = _retained_size((key, snapshot), self.max_bytes)
                except (TypeError, copy.Error):
                    _log.warning(
                        "SWRCache[%s] could not snapshot result for key=%r",
                        self.name,
                        key,
                        exc_info=True,
                    )
                    return result
                with self._lock:
                    if self._gen == gen:
                        self._store_locked(key, snapshot, seq, size_bytes)
            return result

    async def aget_or_compute(self, key: Hashable, fn: Callable[[], T]) -> T:
        """Async-friendly SWR lookup: serves fresh/stale hits on the loop, offloads misses."""
        if self._is_disabled():
            return await asyncio.to_thread(fn)

        hit, value = self._try_get_cached(key, fn)
        if hit:
            return value

        return await asyncio.to_thread(self.get_or_compute, key, fn)

    def invalidate(self, key: Optional[Hashable] = None) -> int:
        """Bump generation and drop ``key`` (or all entries when ``key is None``).

        Bumping the generation guarantees any in-flight background refresh or cold
        computation started before this call will discard its result instead of
        overwriting post-mutation state.
        """
        with self._lock:
            self._gen += 1
            if key is None:
                self._entries.clear()
                self._bytes = 0
            else:
                self._drop_locked(key)
            return self._gen

    def clear(self) -> int:
        """Alias for ``invalidate(None)``."""
        return self.invalidate(None)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "entries": len(self._entries),
                "bytes": self._bytes,
                "max_bytes": self.max_bytes,
                "refreshing": len(self._refreshing),
                "max_refreshes": self.max_refreshes,
                "generation": self._gen,
                "max_entries": self.max_entries,
                "fresh_ttl_s": self.fresh_ttl_s,
                "stale_ttl_s": self.stale_ttl_s,
            }
