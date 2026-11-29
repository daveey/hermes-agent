"""Who set a card's cache-read limit when the newest override only carried it as ``unknown``.

``kanban_spend_budget.cache_attribution`` reads one event. A writer that keeps a cache-read limit records the
attribution the limit had (``cache_read_writer_kind``). Board reviewer grants written before the Board carried
attribution recorded every kept limit as ``unknown``, and each later writer copied that forward, so a limit an
agent set (``hermes kanban spend-budget`` from an owning chat) came to read as possibly a person's: no agent
release could raise it once it was reached (``budget_limit_in_force``), and the card had no agent route left.

:func:`resolve` walks the card's own ``spend_budget_set`` history back from the newest override to the event that
set the value in force and returns that event's attribution, the value a correct carry would have recorded. It
only ever answers ``agent`` for an unbroken chain of non-human carries of one unchanged value that ends at an
event which set that value itself and reads ``agent`` on its own. Anything else (a person in the chain, a
changed value under a carry, a malformed or pre-attribution event, a release written before releases recorded
the field, a chain longer than :data:`MAX_CHAIN`) keeps the newest event's reading, so a limit a person may have
set is never made liftable. History is read, never rewritten.

Only a positive carried value is walked. A carried ``unknown`` over ``None`` (the board limit) or ``0`` (no limit)
keeps its ``unknown`` reading even when an agent first chose it, deliberately: deferring to the board limit or to
none is the default many writers restate, so matching it proves no single origin, and an agent release still keeps
such a limit once it is reached.

The local release (``kanban_release._budget_plan``) uses this walk. The native owner-release proposal does not
(``kanban_release._cache_limit`` ``walk=False``): the Board validates it against the newest override alone.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

MAX_CHAIN = 64  # carries walked back before giving up (the card keeps its ``unknown`` reading)

_CARRIERS = frozenset({"agent", "system"})


def _payloads(conn: sqlite3.Connection, task_id: str) -> list[Any]:
    from hermes_cli import kanban_spend_budget as ksb
    rows = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT ?",
                        (task_id, ksb.OVERRIDE_EVENT, MAX_CHAIN + 2)).fetchall()
    out: list[Any] = []
    for row in rows:
        try:
            out.append(json.loads(row[0] or "{}"))
        except ValueError:
            out.append(None)
    return out


def _pure_carry(data: Any, value: int) -> bool:
    """A non-human writer that kept ``value`` and recorded it as carried with attribution ``unknown``."""
    from hermes_cli import kanban_spend_budget as ksb
    return (isinstance(data, dict) and data.get("cache_read_writer_kind") == "unknown"
            and data.get("writer_kind") in _CARRIERS and ksb._limit_value(data.get("cache_read_tokens")) == value)


def resolve(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The attribution of the cache-read limit in force on ``task_id``: ``cache_attribution`` of its newest
    override, except that a carried ``unknown`` whose origin is provably an agent's reads ``agent``."""
    from hermes_cli import kanban_spend_budget as ksb
    chain = _payloads(conn, task_id)
    newest = chain[0] if chain else None
    if not isinstance(newest, dict):
        return ksb.cache_attribution(None)
    found = ksb.cache_attribution(newest)
    value = ksb._limit_value(newest.get("cache_read_tokens"))
    if found != "unknown" or not value or not _pure_carry(newest, value):
        return found
    for index in range(1, len(chain)):
        data = chain[index]
        if _pure_carry(data, value):
            continue
        first = index + 1 >= len(chain)
        if index > MAX_CHAIN or not _sets(data, value, first, None if first else chain[index + 1]):
            return found
        return "agent" if ksb.cache_attribution(data) == "agent" else found
    return found


def _sets(data: Any, value: int, first: bool, before: Any) -> bool:
    """``data`` chose ``value`` itself: it records no carry, names that value, and it is the card's first
    override or the one before it named another value. A same-value event with no carry field under it may be
    an old restatement of a person's number, and an unreadable one hides what it named: neither is an origin."""
    from hermes_cli import kanban_spend_budget as ksb
    if not isinstance(data, dict) or data.get("cache_read_writer_kind"):
        return False
    if ksb._limit_value(data.get("cache_read_tokens")) != value:
        return False
    return first or (isinstance(before, dict) and ksb._limit_value(before.get("cache_read_tokens")) != value)
