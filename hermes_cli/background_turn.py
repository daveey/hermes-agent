"""One running background pass per process (card t_01a22586ab3c9068). [daveey]

A Desktop ``serve`` backend runs a dozen background producers (session-state, panel feed, annotation,
remote links, chat-closeout, ...) as plain threads next to its request threads. Each producer pass is
mostly short GIL-releasing calls (one ``sqlite3_step`` per row, ``lstat``, ``read``), and a thread that
released the GIL has to win it back from every other runnable thread: with eight producers running at
once that is one context switch per row. Measured on the hub serve (2026-11-30): 122k voluntary
switches/s, 51 s of system CPU in 134 s of process CPU per minute, request p50 above one second. A model
of it (eight threads iterating sqlite rows) does 208k switches/s and 208k rows/s ungated, and 17k
switches/s and 966k rows/s when the threads take turns; its request thread goes from p95 275 ms to 11 ms.

So background passes take turns. :func:`enter` blocks until this thread holds the process's turn and
:func:`leave` hands it to the longest waiter. ``loop_accounting.Pass`` calls them for the outermost pass
of every thread that is not serving a request (no residual scope open, no running event loop), so every
accounted background loop is gated without a change in the loop. A loop with no accounted pass wraps its
pass in :func:`turn`.

The turn is a scheduling hint, never a correctness lock, and it fails open:

* **Round robin, only where called.** :func:`checkpoint` (an explicit call in a long row loop that holds no
  lock a request takes) hands the turn over once the holder has had it for ``QUANTUM_S`` and somebody waits,
  then queues again. Nested accounted passes never yield: a caller may hold a lock a request needs.
* **Blocked holder.** A waiter at the head of the queue that sees the holder neither run nor wait for a
  core for ``STALL_S`` (per-thread ``schedstat``; Linux) takes the turn. The former holder notices at its
  next checkpoint and queues again; until then it runs beside the new holder. A holder waiting on a lock,
  a subprocess or the network therefore never stops the other producers for longer than about two
  ``STALL_S``. A holder kept off the GIL by request threads can look blocked too; the cost is one more
  producer running beside it, which is today's behaviour.
* **Bounded wait.** After one ``MAX_WAIT_S`` timeout the rest of the pass runs without the turn (today's
  behaviour); successful re-queues at explicit checkpoints each wait afresh. This is also the only release
  where thread CPU is not readable (macOS). A holder thread that ended without :func:`leave` is taken from.
* **Requests are never gated**, nor is anything on an event-loop thread.

Off until :func:`configure` enables it (``loop_accounting.start`` does, for the gateway, ``serve`` and the
``tui`` backend); ``loop_accounting.background_turn: false`` in config.yaml or ``HERMES_BACKGROUND_TURN=0``
keeps it off. Counters (:func:`snapshot`) are written into the loop-accounting snapshot as ``background_turn``.
"""

from __future__ import annotations

import collections
import contextlib
import os
import threading
import time
from typing import Any, Iterator, Optional

KILL_SWITCH_ENV = "HERMES_BACKGROUND_TURN"  # health: allow HX002 -- kill switch of a default-on scheduler
QUANTUM_S = 0.1
STALL_S = 0.05
MAX_WAIT_S = 2.0
STALL_CPU_SHARE = 0.1  # a holder that used less than this share of a stall window is blocked, not running

_perf = time.perf_counter
_ident = threading.get_ident
_native_id = threading.get_native_id


class _Turn:
    """FIFO turn with hand-off; see the module docstring. ``owner`` is a thread ident or None."""

    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.owner: Optional[int] = None
        self.owner_tid = 0
        self.since = 0.0
        self.queue: collections.deque = collections.deque()  # (ident, native id, Event)
        self.stats = dict.fromkeys(("acquires", "waits", "handoffs", "yields", "steals", "timeouts"), 0)
        self.wait_s = 0.0
        self.wait_max_s = 0.0

    def _grant(self, ident: int, tid: int) -> None:
        self.owner, self.owner_tid, self.since = ident, tid, _perf()

    def acquire(self) -> bool:
        """Take the turn; False when this thread runs without it (bounded wait elapsed)."""
        me, tid = _ident(), _native_id()
        with self.mu:
            self.stats["acquires"] += 1
            if self.owner is None and not self.queue:
                self._grant(me, tid)
                return True
            if self.owner == me:
                return True
            handed = threading.Event()
            entry = (me, tid, handed)
            self.queue.append(entry)
            self.stats["waits"] += 1
        began = _perf()
        try:
            return self._wait(entry, began)
        except BaseException:  # an interrupt must not strand the entry (or a turn already handed to it)
            with self.mu:
                if entry in self.queue:
                    self.queue.remove(entry)
                elif self.owner == me:
                    self._handoff()
            raise
        finally:
            waited = _perf() - began
            with self.mu:
                self.wait_s += waited
                self.wait_max_s = max(self.wait_max_s, waited)

    def _wait(self, entry: tuple, began: float) -> bool:
        me, tid, handed = entry
        watched: Optional[tuple] = None  # (holder ident, since, cpu, at): one holder's CPU over a stall window
        while True:
            if handed.wait(STALL_S):
                return True
            now = _perf()
            with self.mu:
                if handed.is_set():
                    return True
                if self.owner is None:  # the holder left between its release and our queueing: cannot
                    self.queue.remove(entry)  # happen under mu, kept so a logic slip never strands a waiter
                    self._grant(me, tid)
                    return True
                if now - began >= MAX_WAIT_S:
                    self.queue.remove(entry)
                    self.stats["timeouts"] += 1
                    return False
                if self.queue[0] is not entry:
                    continue
                holder, holder_tid, since = self.owner, self.owner_tid, self.since
            if not _alive(holder):  # the holder ended without leave(): nobody else can release it
                with self.mu:
                    if self.owner == holder and self.since == since and self.queue and self.queue[0] is entry:
                        self.queue.popleft()
                        self._grant(me, tid)
                        self.stats["steals"] += 1
                        return True
                continue
            cpu = _thread_cpu(holder_tid)
            if cpu is None:
                continue
            if watched is None or watched[0] != holder or watched[1] != since:
                watched = (holder, since, cpu, now)
                continue
            if now - watched[3] < STALL_S:
                continue
            blocked = cpu - watched[2] < STALL_CPU_SHARE * (now - watched[3])
            watched = (holder, since, cpu, now)
            if not blocked:
                continue
            with self.mu:
                if handed.is_set():
                    return True
                if self.owner == holder and self.since == since and self.queue and self.queue[0] is entry:
                    self.queue.popleft()
                    self._grant(me, tid)
                    self.stats["steals"] += 1
                    return True

    def release(self) -> None:
        me = _ident()
        with self.mu:
            if self.owner != me:  # taken from a blocked holder: nothing to hand over
                return
            self._handoff()

    def _handoff(self) -> None:
        if self.queue:
            ident, tid, handed = self.queue.popleft()
            self._grant(ident, tid)
            self.stats["handoffs"] += 1
            handed.set()
        else:
            self.owner = None

    def checkpoint(self) -> bool:
        """Let a waiter run when this thread has had its quantum, or lost the turn while blocked.
        False when the re-queue timed out (this thread then runs without the turn)."""
        me = _ident()
        if self.owner == me and (not self.queue or _perf() - self.since < QUANTUM_S):
            return True  # lock-free fast path: a stale read only delays the yield to the next checkpoint
        with self.mu:
            if self.owner == me:
                if not self.queue or _perf() - self.since < QUANTUM_S:
                    return True
                self.stats["yields"] += 1
                self._handoff()
        return self.acquire()


def _alive(ident: int) -> bool:
    return any(t.ident == ident for t in threading.enumerate())


def _thread_cpu(tid: int) -> Optional[float]:
    """Seconds thread ``tid`` of this process has been running or runnable (Linux), else None. Time on
    the run queue counts: on a loaded host a holder that waits for a core is not blocked."""
    try:
        with open(f"/proc/self/task/{tid}/schedstat", "rb") as fh:
            ran, queued = fh.read().split()[:2]
        return (int(ran) + int(queued)) / 1e9
    except (OSError, ValueError):
        return None


_turn = _Turn()
_state: dict[str, Any] = {"enabled": False, "pid": os.getpid()}
_local = threading.local()


def configure(enabled: bool) -> bool:
    """Switch turn-taking on or off for this process; the env kill switch wins. Returns the result."""
    _state["enabled"] = bool(enabled) and os.environ.get(KILL_SWITCH_ENV, "").strip() != "0"
    return _state["enabled"]


def enabled() -> bool:
    return _state["enabled"]


def enter() -> bool:
    """Take the turn for a background pass on this thread (reentrant). True when :func:`leave` is owed."""
    if not _state["enabled"]:
        return False
    depth = getattr(_local, "depth", 0)
    if depth == 0:
        # An exception from the wait leaves the queue and the depth as they were.
        # False: the bounded wait elapsed, so the rest of this pass runs without the turn.
        _local.ungated = not _turn.acquire()
    _local.depth = depth + 1
    return True


def leave() -> None:
    depth = getattr(_local, "depth", 0) - 1
    _local.depth = max(depth, 0)
    if depth == 0:
        _turn.release()


def checkpoint() -> None:
    """Yield the turn to a waiter if due. A no-op off a gated pass; safe anywhere in a background pass."""
    if getattr(_local, "depth", 0) > 0 and not getattr(_local, "ungated", False):
        if not _turn.checkpoint():
            _local.ungated = True  # MAX_WAIT_S bounds the whole pass, not each nested boundary


@contextlib.contextmanager
def turn() -> Iterator[None]:
    """One background pass of a loop that has no accounted pass."""
    owed = enter()
    try:
        yield
    finally:
        if owed:
            leave()


def snapshot() -> dict[str, Any]:
    with _turn.mu:
        return {"enabled": _state["enabled"], **_turn.stats, "wait_s": round(_turn.wait_s, 3),
                "wait_max_s": round(_turn.wait_max_s, 3), "queued": len(_turn.queue),
                "held": _turn.owner is not None}


def reset() -> None:
    """Forget every holder, waiter and counter (tests, and the child of a fork)."""
    global _turn, _local
    _turn = _Turn()
    _local = threading.local()


def _after_fork_child() -> None:
    reset()  # the holder and the waiters are threads of the parent


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_child)
