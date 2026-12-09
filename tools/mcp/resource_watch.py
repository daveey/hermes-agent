"""Session-local resource cache and bounded, best-effort automatic MCP watches.

All state belongs to one connection and is accessed only on the MCP event loop.
Cache freshness never depends on receiving notifications: every entry has a TTL.
An unacknowledged watch RPC stops admission until the next connection; forgetting
an uncertain subscription locally would defeat the remote eight-slot bound.
"""

import asyncio
import contextlib
import logging
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from tools.mcp.common import mcp_field

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Entry:
    result: Any
    expires: float
    size: int


class ResourceWatch:
    """One server session's cache and hot URI set, not a process-global URI cache."""

    def __init__(self, session, rpc_lock, *, can_subscribe: bool = False,
                 clock=time.monotonic, debounce: float = 0.250, rpc_timeout: float = 5.0):
        self.session = session
        self._rpc_lock = rpc_lock
        self._can_subscribe = can_subscribe
        self._clock = clock
        self._debounce = debounce
        self._rpc_timeout = rpc_timeout
        self._cache: OrderedDict[str, _Entry] = OrderedDict()
        self._bytes = 0
        self._generation = 0
        self._hot: OrderedDict[str, None] = OrderedDict()
        self._active: set[str] = set()
        self._halted = False
        self._closed = False
        self._timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task | None = None

    def invalidate(self, uri: str | None = None) -> None:
        """Advance the fence BEFORE dropping data, including reads still in flight.

        A single generation deliberately invalidates unrelated in-flight reads too:
        this avoids an unbounded per-URI tombstone map under notification floods.
        """
        self._generation += 1
        if uri is None:
            self._cache.clear()
            self._bytes = 0
        else:
            entry = self._cache.pop(uri, None)
            if entry is not None:
                self._bytes -= entry.size

    async def read(self, uri: str):
        entry = self._cache.pop(uri, None)
        if entry is not None:
            self._bytes -= entry.size
            if entry.expires > self._clock():
                self._cache[uri] = entry
                self._bytes += entry.size
                self._touch(uri)
                return entry.result
        generation = self._generation
        result = await self.session.read_resource(uri)
        self._touch(uri)
        if not self._closed and generation == self._generation:
            self._store(uri, result)
        return result

    def _store(self, uri: str, result) -> None:
        ttl = mcp_field(result, "ttl_ms", "ttlMs", 30_000)
        if ttl is None:
            ttl = 30_000
        # Malformed hints must not create infinite lifetimes or crash a successful read.
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
            return
        try:
            ttl_seconds = float(ttl) / 1000
        except OverflowError:
            return
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            return
        try:
            payload = result.model_dump_json(by_alias=True).encode("utf-8")
        except (AttributeError, TypeError, ValueError):
            return  # An opaque SDK result is readable, but cannot be safely byte-accounted.
        size = len(uri.encode("utf-8")) + len(payload)
        previous = self._cache.pop(uri, None)
        if previous is not None:
            self._bytes -= previous.size
        if size > 16 * 1024 * 1024:
            return
        while self._cache and (len(self._cache) >= 256 or self._bytes + size > 16 * 1024 * 1024):
            _, evicted = self._cache.popitem(last=False)
            self._bytes -= evicted.size
        self._cache[uri] = _Entry(result, self._clock() + ttl_seconds, size)
        self._bytes += size

    def _touch(self, uri: str) -> None:
        if self._closed or self._halted or not self._can_subscribe:
            return
        self._hot.pop(uri, None)
        self._hot[uri] = None
        if len(self._hot) > 8:
            self._hot.popitem(last=False)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._task is None and self._active != set(self._hot):
            self._timer = asyncio.get_running_loop().call_later(self._debounce, self._start_rotation)

    def _start_rotation(self) -> None:
        self._timer = None
        if not self._closed and not self._halted:
            self._task = asyncio.create_task(self._rotate())

    async def _rotate(self) -> None:
        try:
            async with self._rpc_lock:
                # Retire first, never remove the local reservation before the ACK.
                for uri in tuple(self._active):
                    if uri not in self._hot:
                        await asyncio.wait_for(self.session.unsubscribe_resource(uri), self._rpc_timeout)
                        self._active.remove(uri)
                for uri in tuple(self._hot):
                    if uri not in self._active and uri in self._hot:
                        if len(self._active) >= 8:
                            break
                        self._active.add(uri)  # reserve even if subscribe times out after dispatch
                        await asyncio.wait_for(self.session.subscribe_resource(uri), self._rpc_timeout)
        except BaseException as exc:
            self._halted = True
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not isinstance(exc, Exception):
                raise
            logger.warning("MCP resource watch admission halted until reconnect: %s", exc)
        finally:
            self._task = None
            if not self._closed and not self._halted and self._active != set(self._hot):
                self._timer = asyncio.get_running_loop().call_later(self._debounce, self._start_rotation)

    async def close(self) -> None:
        """Transport teardown owns remote cleanup; never re-use uncertain slots."""
        self._closed = True
        self.invalidate()
        self._hot.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        task = self._task
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def resource_watch(server) -> ResourceWatch:
    """Lazily bind to the exact session used by the admitted RPC (also useful to embedders)."""
    watch = getattr(server, "_resource_watch", None)
    if watch is None or watch.session is not server.session:
        caps = getattr(getattr(server, "initialize_result", None), "capabilities", None)
        resources = getattr(caps, "resources", None)
        watch = ResourceWatch(server.session, server._rpc_lock,
                              can_subscribe=getattr(resources, "subscribe", False) is True)
        server._resource_watch = watch
    return watch
