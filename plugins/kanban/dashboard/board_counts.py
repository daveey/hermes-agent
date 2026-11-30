"""Switcher counts need no schema reconciliation or writer initialization.

GET /boards is polled continuously, and every board's count query used to open a
fresh guarded connection. The last counts per board file are kept, keyed on
``board_rows.content_version`` (observer generation plus the P2 change cursor, or the
commit key on a legacy board without one). An unchanged board costs the key read on a
retained connection and opens nothing. There is no timer: the key alone decides.

A changed board is updated per task, not re-counted. The entry keeps native SQLite
statuses and the P2 cursor it was read at. FULL uses an exact aggregate and copies
id/status inside SQLite into a private memory source; no per-task Python rows cross
the read boundary. Deltas read only changed tasks' prior/current statuses in ONE
snapshot. No board handle or transaction is retained in the status source.
The whole table is read only when the cursor declines (first read, new file or WAL
generation, schema change, an older writer's trigger), or more than DELTA_MAX tasks
moved. Dirty-ID enumeration itself is bounded. Legacy boards retain exact GROUP BY.
[daveey] t_01a22ab33f5dde0a preserves the P2 changed-read scaling contract; replacing
all changed reads with GROUP BY regressed at 200k tasks (rejected PR #4898).
"""
from collections import OrderedDict
from contextlib import closing
import sqlite3
import threading
from typing import Optional

from hermes_cli import kanban_db
from hermes_cli import kanban_task_change
from hermes_cli.kanban_generation import open_ro
from plugins.kanban.dashboard import board_rows

MAX_CACHED = 64  # board files with remembered counts
DELTA_MAX = 512  # more changed tasks than this re-reads the board in full
_CHUNK = 500  # ids per IN list (below SQLite's default 999 host parameters)

_lock = threading.Lock()
# path -> (key, counts, state); state is None (legacy board) or (cursor, private native statuses)
_cached: "OrderedDict[str, tuple[tuple, dict[str, int], Optional[tuple]]]" = OrderedDict()
_path_locks: dict[str, threading.Lock] = {}


def _delta(conn, prev, changed):
    counts, state = prev
    counts = dict(counts)
    source = state[1]
    source.attach(conn)
    ids = list(changed)
    for i in range(0, len(ids), _CHUNK):
        part = ids[i:i + _CHUNK]
        placeholders = ','.join('?' * len(part))
        before = dict(source.before(conn, placeholders, part))
        now = dict(conn.execute(
            f"SELECT id, status FROM tasks WHERE id IN ({placeholders})", part))
        for status in before.values():
            left = counts[status] - 1
            if left:
                counts[status] = left
            else:
                del counts[status]
        for status in now.values():
            counts[status] = counts.get(status, 0) + 1
        source.replace(conn, placeholders, part, now)
    return counts, source


def _query(path, prev: Optional[tuple] = None) -> tuple[dict[str, int], Optional[tuple]]:
    """Counts, P2 cursor and private native statuses from one guarded snapshot.

    Only the private attached memory database is writable. Committing publishes
    its status changes; closing releases the board snapshot on success or failure.
    The caller unpublishes prev before entering, so failure cannot reuse it.
    """
    from plugins.kanban.dashboard.board_count_status import StatusSource

    with closing(open_ro(path)) as conn:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN")
        try:
            prev_state = prev[1] if prev is not None else None
            changed, cursor = kanban_task_change.changed_since(
                conn, prev_state[0] if prev_state is not None else None, limit=DELTA_MAX)
            if cursor is None:
                return {status: int(n) for status, n in conn.execute(
                    "SELECT status, COUNT(*) FROM tasks GROUP BY status")}, None
            if prev_state is None or not isinstance(changed, frozenset):
                counts = {status: int(n) for status, n in conn.execute(
                    "SELECT status, COUNT(*) FROM tasks GROUP BY status")}
                source = StatusSource()
                source.attach(conn)
                source.build(conn)
            else:
                counts, source = _delta(conn, prev, changed)
            conn.commit()
            return counts, (cursor, source)
        finally:
            if conn.in_transaction:
                conn.rollback()


def _path_lock(key: str) -> threading.Lock:
    with _lock:
        lock = _path_locks.get(key)
        if lock is None:
            lock = _path_locks[key] = threading.Lock()
        return lock


def board_counts(slug: str) -> dict[str, int]:
    """Read existing tasks.status, including legacy boards; never create a store.

    Use the generation-guarded board connection, including its missing WAL
    sidecar fallback. Private-memory writes use an independent authorizer that
    denies writes to the board or temp schema. Writers still own migrations.
    The key is read before the query, so a commit that lands during the query
    is read again next time. An unobservable board (key None) and a failed
    query store nothing. A hit returns a copy: callers mutate and serialize it.
    One refresh per board file at a time, under its path lock: the entry is taken out
    while it is updated, so a failure leaves nothing (the next read is FULL).
    """
    try:
        path = kanban_db.kanban_db_path(board=slug)
        key = str(path)
        ver = board_rows.content_version(key)
        if ver is None:
            with _lock:
                _cached.pop(key, None)
            return _query(path)[0]
        with _path_lock(key):
            with _lock:
                hit = _cached.get(key)
                if hit is not None and hit[0] == ver:
                    _cached.move_to_end(key)
                    return dict(hit[1])
                if hit is not None:
                    del _cached[key]
            counts, state = _query(path, (hit[1], hit[2]) if hit is not None else None)
            with _lock:
                _cached[key] = (ver, counts, state)
                _cached.move_to_end(key)
                while len(_cached) > MAX_CACHED:
                    _cached.popitem(last=False)
            return dict(counts)
    except (OSError, ValueError, sqlite3.Error):
        return {}


def clear() -> None:
    """Forget every remembered count (tests)."""
    with _lock:
        _cached.clear()
