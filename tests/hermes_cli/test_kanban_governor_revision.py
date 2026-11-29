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


def test_generation_is_owned_by_installed_core_schema(tmp_path, monkeypatch):
    import json
    from hermes_cli import kanban_db_connect as kbc, kanban_schema_owner as schema_owner
    from tests.hermes_cli.kanban_sync_support import kanban_home
    home = kanban_home(tmp_path, monkeypatch)
    monkeypatch.setattr(schema_owner, '_DECISIONS', {})
    monkeypatch.setattr(schema_owner, 'READ_ONLY', {})
    path = home / 'kanban.db'
    from contextlib import closing
    with closing(kbc.connect(path)) as db:
        assert revisions.read(db)
        assert 'kanban_governor_revision' in schema_owner._reference_schema()
        for name in revisions._TRIGGERS:
            db.execute(f'DROP TRIGGER {name}')
        db.execute('DROP TABLE kanban_governor_revision')
    kbc._INITIALIZED_PATHS.discard(str(path.resolve()))
    installed = home / 'hermes-agent'
    (installed / 'hermes_cli').mkdir(parents=True)
    (installed / 'install-stamp.json').write_text(json.dumps({'commit': '2cc7101849' + '0' * 30}))
    db = kbc.connect(path)
    try:
        with pytest.raises(schema_owner.BoardSchemaNotOwned):
            db.execute("UPDATE tasks SET title='foreign mutation'")
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='kanban_governor_revision'").fetchone()
    finally:
        db.close()
        kbc._INITIALIZED_PATHS.discard(str(path.resolve()))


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
