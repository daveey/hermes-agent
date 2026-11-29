"""Native canonical-board task generations for observational governor evidence.

Installed by ordinary schema initialization, never by an observer. This counter
is a source generation, not a digest, dispatch receipt or permission to run work.
Synced boards additionally need authenticated canonical feed qualification.
"""
from __future__ import annotations

import sqlite3
import uuid

_TABLE = 'kanban_governor_revision'
_TRIGGERS = {
    'kanban_governor_tasks_' + op.lower():
        f'CREATE TRIGGER kanban_governor_tasks_{op.lower()} AFTER {op} ON tasks '
        f'BEGIN UPDATE {_TABLE} SET task_revision=task_revision+1 WHERE singleton=1; END'
    for op in ('INSERT', 'UPDATE', 'DELETE')
}


def install(conn: sqlite3.Connection) -> None:
    """Writer-side additive migration; repairing coverage invalidates old samples."""
    conn.execute(f'CREATE TABLE IF NOT EXISTS {_TABLE} ('
                 'singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
                 'incarnation TEXT NOT NULL, task_revision INTEGER NOT NULL CHECK(task_revision>=0))')
    conn.execute(f'INSERT INTO {_TABLE} SELECT 1,?,0 WHERE NOT EXISTS (SELECT 1 FROM {_TABLE})',
                 (str(uuid.uuid4()),))
    existing = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    for name, sql in _TRIGGERS.items():
        if existing.get(name) != sql:
            conn.execute(f'DROP TRIGGER IF EXISTS {name}')
            conn.execute(sql)
            conn.execute(f'UPDATE {_TABLE} SET task_revision=task_revision+1 WHERE singleton=1')


def read(conn: sqlite3.Connection) -> dict:
    """Fail closed when coverage is absent/damaged; no stat/hash fallback."""
    existing = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    if any(existing.get(name) != sql for name, sql in _TRIGGERS.items()):
        raise ValueError('governor task generation coverage unavailable')
    row = conn.execute(f'SELECT incarnation,task_revision FROM {_TABLE} WHERE singleton=1').fetchone()
    if row is None:
        raise ValueError('governor task generation missing')
    incarnation, revision = row
    if (not isinstance(incarnation, str) or str(uuid.UUID(incarnation)) != incarnation or
            type(revision) is not int or revision < 0):
        raise ValueError('governor task generation malformed')
    return dict(incarnation=incarnation, task_revision=revision)
