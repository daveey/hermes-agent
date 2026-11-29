"""Cooperative archive deadlines, shared by scanning, hardening and Git calls.

No background thread may outlive a refused archive and publish or mutate it.
Expiry unwinds normally through the existing partial-archive cleanup. Filesystem
syscalls are not preemptible; bounded chunks/checkpoints limit work between them.
"""
from contextvars import ContextVar
from functools import wraps
import re
from typing import Callable

from hermes_cli.git_budget import GitUnchecked, deadline_budget

WORKSPACE_SECONDS = 60.0
_current: ContextVar[Callable[[float], float] | None] = ContextVar("scratch_archive_budget", default=None)


def timeout(cap):
    budget = _current.get()
    try:
        return cap if budget is None else budget(cap)
    except GitUnchecked as exc:
        from hermes_cli.kanban_scratch_archive import ArchiveRefused
        raise ArchiveRefused("archive budget exhausted; deferred to retry_at") from exc


def checkpoint():
    timeout(0)


def bounded(function):
    """Consume an optional per-call allowance without changing legacy callers."""
    @wraps(function)
    def run(*args, budget_seconds=None, **kwargs):
        seconds = WORKSPACE_SECONDS if budget_seconds is None else min(WORKSPACE_SECONDS, budget_seconds)
        token = _current.set(deadline_budget(seconds))
        try:
            checkpoint()
            return function(*args, **kwargs)
        except GitUnchecked as exc:
            from hermes_cli.kanban_scratch_archive import ArchiveRefused
            raise ArchiveRefused("archive budget exhausted; deferred to retry_at") from exc
        finally:
            _current.reset(token)
    return run


def pytest_output(rel):
    """Skip optional Git summaries only; the complete payload still keeps every byte."""
    return any(part.startswith("pytest-of-") or re.fullmatch(r"pytest-\d+", part)
               for part in rel.split("/"))
