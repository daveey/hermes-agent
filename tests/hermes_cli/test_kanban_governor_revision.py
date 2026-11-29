"""Governor evidence must detect changes even when task/owner values return to A."""
import sqlite3

import pytest

from hermes_cli import kanban_dispatch_owner as owners
from hermes_cli import kanban_governor_revision as revisions


@pytest.fixture
def board(tmp_path):
    path = tmp_path / 'board.db'
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY,status TEXT)')
    revisions.install(conn)
    yield conn, path
    conn.close()


def test_revision_catches_new_work_and_terminal_aba(board):
    conn, _ = board
    first = revisions.read(conn)
    conn.execute("INSERT INTO tasks VALUES('new','ready')")
    opened = revisions.read(conn)
    conn.execute("UPDATE tasks SET status='done' WHERE id='new'")
    conn.execute("DELETE FROM tasks WHERE id='new'")
    terminal = revisions.read(conn)
    assert first['incarnation'] == terminal['incarnation']
    assert first['task_revision'] < opened['task_revision'] < terminal['task_revision']


def test_revision_is_transactional_and_survives_reopen(board):
    conn, path = board
    first = revisions.read(conn)
    conn.execute('BEGIN')
    conn.execute("INSERT INTO tasks VALUES('rolled-back','ready')")
    conn.rollback()
    assert revisions.read(conn) == first
    with sqlite3.connect(path) as other:
        assert revisions.read(other) == first
    revisions.install(conn)
    assert revisions.read(conn) == first


def test_missing_or_damaged_generation_never_becomes_zero(board):
    conn, _ = board
    conn.execute('DROP TRIGGER kanban_governor_tasks_insert')
    with pytest.raises(ValueError, match='coverage'):
        revisions.read(conn)
    revisions.install(conn)
    assert revisions.read(conn)['task_revision'] > 0
    conn.execute('DELETE FROM kanban_governor_revision')
    with pytest.raises(ValueError, match='missing'):
        revisions.read(conn)


def test_replacement_has_distinct_incarnation(board):
    conn, _ = board
    first = revisions.read(conn)
    with sqlite3.connect(':memory:') as other:
        other.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY,status TEXT)')
        revisions.install(other)
        assert revisions.read(other)['incarnation'] != first['incarnation']


def test_owner_setter_advances_generation_on_aba(board, monkeypatch):
    _, path = board
    from hermes_cli import kanban_db as kb
    monkeypatch.setattr(kb, '_assert_not_delegated_child_mutation', lambda: None)
    owners.set_dispatch_owner(path, 'owner-a')
    first = owners.owner_binding(path)
    owners.set_dispatch_owner(path, 'owner-b')
    owners.set_dispatch_owner(path, 'owner-a')
    last = owners.owner_binding(path)
    assert first['dispatch_owner'] == last['dispatch_owner'] == 'owner-a'
    assert first['owner_generation'] < last['owner_generation']
    owners.set_dispatch_owner(path, None)
    assert owners.owner_binding(path)['owner_generation'] > last['owner_generation']
