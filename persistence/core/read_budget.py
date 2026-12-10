"""Request-local browse budget; never mutates a shared transport's timeout.

The budget spans network calls and retries; interactive HTTP consumes response
bodies within the remaining wall deadline. Callers must still bound CPU work.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import time

from persistence.core.errors import StoreUnavailable

_deadline: ContextVar[float | None] = ContextVar("browse_deadline", default=None)

INTERACTIVE_READ_METHODS = frozenset({
    "session.list", "session.most_recent", "session.resume", "session.history",
    "session.active_list", "session.status", "session.usage", "session.context_breakdown",
    "session.events.since", "session.events.stats", "session.control.read",
    "session.foreign.list", "session.foreign.preview", "subagent.list", "subagent.tail",
    "spawn_tree.list", "delegation.status", "config.get", "model.options",
    "session.stats", "session.account_usage",
})


def budget_active() -> bool:
    return _deadline.get() is not None


def remaining_timeout(timeout: float) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise StoreUnavailable("Session browse deadline exceeded; retry the read")
    return min(timeout, remaining)


@contextmanager
def read_budget(seconds: float = 8.0):
    previous = _deadline.get()
    deadline = time.monotonic() + seconds
    token = _deadline.set(min(previous, deadline) if previous is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def retry_sleep(seconds: float) -> None:
    # Do not spend the remaining request budget asleep, then start another call.
    remaining_timeout(seconds + 0.001)
    deadline = _deadline.get()
    if deadline is not None and deadline - time.monotonic() <= seconds:
        raise StoreUnavailable("Session browse deadline exceeded; retry the read")
    time.sleep(seconds)
