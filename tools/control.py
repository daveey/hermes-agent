"""Invocation-lifetime bridge to the existing coalesced thread control signals.

The producers address synchronous tool-worker threads, not asyncio tasks. Do not
interpret a loop thread's bits as belonging to whichever task happens to poll.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Literal

from gateway.session_context import get_session_env
from hermes_constants import hermes_home_key
from hermes_scope import current_scope
from tools import context


@dataclass
class _Invocation:
    aliases: frozenset[int]
    synchronous: bool
    owner: tuple
    active: bool = True


_invocation: contextvars.ContextVar[_Invocation | None] = contextvars.ContextVar(
    "hermes_tool_control_invocation", default=None,
)
_execution_thread: contextvars.ContextVar[threading.Thread | None] = contextvars.ContextVar(
    "hermes_tool_control_execution_thread", default=None,
)


def _in_async_task() -> bool:
    try:
        return asyncio.current_task() is not None
    except RuntimeError:  # no running loop on a synchronous worker
        return False


def _owner() -> tuple:
    return hermes_home_key(), current_scope(), get_session_env("HERMES_SESSION_ID", "")


def copy_context_for_sync_work(target: threading.Thread) -> contextvars.Context:
    """Copy runtime context without laundering a task's borrowed thread control.

    A task can inherit a synchronous dispatch context via asyncio.run/create_task.
    Moving its poll onto a deadline thread must not turn it into the owner.
    Only an already authorized synchronous thread can hand off to this exact
    Thread object; generic context copies never confer destination authority.
    """
    copied = contextvars.copy_context()
    if _in_async_task() or _execution_thread.get() is not threading.current_thread():
        copied.run(_invocation.set, None)
    copied.run(_execution_thread.set, target)
    return copied


@contextmanager
def bound_tool_control() -> Iterator[None]:
    """Bind only at real synchronous dispatch; copied deadline contexts borrow its lifetime."""
    inherited = _invocation.get()
    if inherited is not None and inherited.active:
        yield
        return
    # Refuse polling even if a synchronous handler is called on an event-loop thread.
    aliases = frozenset(tid for tid in (threading.get_ident(), context.acting_for_tid.get()) if tid is not None)
    invocation = _Invocation(aliases, synchronous=not _in_async_task(), owner=_owner())
    token = _invocation.set(invocation)
    thread_token = _execution_thread.set(threading.current_thread())
    try:
        yield
    finally:
        with context._lock:
            invocation.active = False
        _invocation.reset(token)
        _execution_thread.reset(thread_token)


def poll_tool_control() -> Literal["continue", "yield", "stop"]:
    """Poll the bound synchronous invocation, never a foreign or recycled physical thread.

    Stop is persistent and takes precedence without consuming yield. Current and
    acting-for aliases captured at dispatch coalesce to one yield under one lock.
    No binding, an expired binding, and asyncio task callers raise RuntimeError.
    """
    invocation = _invocation.get()
    if (invocation is None or not invocation.synchronous or _in_async_task()
            or _execution_thread.get() is not threading.current_thread()):
        raise RuntimeError("tool control requires a bound synchronous tool invocation")
    if invocation.owner != _owner():
        raise RuntimeError("tool control invocation belongs to another profile, scope or session")
    with context._lock:
        if not invocation.active:
            raise RuntimeError("tool control invocation has ended")
        if invocation.aliases & context._interrupted_threads:
            return "stop"
        if invocation.aliases & context._yield_threads:
            context._yield_threads.difference_update(invocation.aliases)
            return "yield"
        return "continue"
