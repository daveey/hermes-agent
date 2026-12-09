"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

import re

import time

from typing import Any

from typing import Iterator

from typing import Optional

def check_respawn_guard(conn: Any, task_id: str, *, lane: str='ready') -> Optional[str]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

_STAMPING_OUTCOMES = frozenset({"spawn_failed", "timed_out", "gave_up"})

def _blocker_evidence(stamp: Any, latest_run: Optional[Any]) -> Optional[str]:
    """Text that may still claim a quota/auth blocker, or None.

    None while the stamp is cleared (the operator's retry latch). Otherwise the latest ended run's
    own ``error``; the stamp stands in when there is no ended run at all (boards migrated from
    ``last_spawn_error``) or the latest run is a stamping failure that recorded no text."""
    if stamp is None:
        return None
    if latest_run is None:
        return _kb._lossy_text(stamp)
    if latest_run["error"] is not None:
        return _kb._lossy_text(latest_run["error"])
    return _kb._lossy_text(stamp) if latest_run["outcome"] in _STAMPING_OUTCOMES else None

def _rows_since(conn: Any, table: str, task_id: str, since: int, where: str='', *, cols: str='', strict: bool=False, unreadable: Optional[int]=None) -> Iterator[tuple[int, Any]]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Only an ``assigned`` event that moves the card to a DIFFERENT profile is
    a handoff. A no-op re-assign (dev→dev via CLI/dashboard/``reassign
    --reclaim``), an unassign, or the dispatcher's own
    ``kanban.default_assignee`` write would otherwise lift ``active_pr`` for
    the very implementer that opened the PR. Events without ``from`` (written
    before it was recorded) are not trusted as handoffs — fail closed."""
    if kind != "assigned":
        return True
    data = _kb._json_or(payload, {})
    if not isinstance(data, dict) or data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to

from hermes_cli import kanban_db as _kb
