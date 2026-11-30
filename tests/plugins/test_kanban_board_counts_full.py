"""FULL count refreshes retain native statuses, not one Python row per task."""
from contextlib import closing
import gc
import sqlite3
import weakref

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_activity_revision as revision
from hermes_cli import kanban_task_change as changes
from plugins.kanban.dashboard import board_counts, board_rows
from plugins.kanban.dashboard.board_count_status import StatusSource
from tests.plugins import test_kanban_board_counts_delta as helpers

board = helpers.board
reset = helpers.reset
statements = helpers.statements


def test_full_transfers_buckets_not_every_task(board, monkeypatch):
    mod, _client, _reads = board
    helpers._seed(32)
    real = board_counts.open_ro
    transferred = []

    class Rows:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            for row in self.cursor:
                transferred.append(row)
                yield row

    class Reader:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            result = self.conn.execute(sql, *args)
            if sql.lstrip().upper().startswith('SELECT') and 'FROM tasks' in sql:
                return Rows(result)
            return result

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(board_counts, 'open_ro', lambda *a, **k: Reader(real(*a, **k)))
    assert helpers._counts(mod) == {'ready': 32}
    assert len(transferred) <= 2, transferred
    transferred.clear()
    assert helpers._counts(mod) == {'ready': 32}
    assert not transferred
    with closing(kbc.connect()) as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id=(SELECT id FROM tasks LIMIT 1)")
        conn.commit()
    assert helpers._counts(mod) == helpers._exact() == {'ready': 31, 'done': 1}
    assert len(transferred) <= 2, transferred


@pytest.mark.parametrize('sql', [
    "UPDATE tasks SET status='done'", "DELETE FROM tasks",
    "INSERT INTO tasks(id,title,assignee,created_at) VALUES ('unauthorized','x','w',1)",
    "CREATE TABLE main.forbidden(x)", "DROP TABLE tasks", "ALTER TABLE tasks ADD COLUMN forbidden",
    "CREATE INDEX main.forbidden ON tasks(status)", "CREATE TEMP TABLE forbidden(x)",
    "CREATE TEMP TRIGGER forbidden AFTER INSERT ON main.tasks BEGIN SELECT 1; END",
    "ATTACH DATABASE ':memory:' AS forbidden", "DETACH DATABASE board_count_status",
    "PRAGMA writable_schema=ON", "PRAGMA user_version=999", "PRAGMA journal_mode=OFF",
])
def test_private_writes_cannot_write_source_even_on_rw_fallback(board, sql):
    helpers._seed(2)
    # open_ro's actual fallback keeps URI support. Without uri=True SQLite can
    # treat an attached memory URI as a disk filename, invalidating this model.
    with closing(sqlite3.connect(kb.kanban_db_path().as_uri() + '?mode=rw', uri=True)) as conn:
        # A writable source models the sidecar fallback; OS readonly protection
        # must not mask a broken authorizer.
        conn.execute("UPDATE tasks SET title='rw control'")
        conn.commit()
        before = list(conn.execute('SELECT id,status,title FROM tasks'))
        schema = list(conn.execute('SELECT name,sql FROM sqlite_master'))
        conn.execute('PRAGMA query_only=ON')
        source = StatusSource()
        source.attach(conn)
        source.build(conn)
        assert dict(source.keeper.execute('SELECT status,COUNT(*) FROM statuses GROUP BY status')) == {'ready': 2}
        assert not next(row[2] for row in conn.execute('PRAGMA database_list') if row[1] == 'board_count_status')
        with pytest.raises(sqlite3.DatabaseError, match='authorized'):
            conn.execute(sql)
        conn.commit()
        assert list(conn.execute('SELECT id,status,title FROM tasks')) == before
        assert list(conn.execute('SELECT name,sql FROM sqlite_master')) == schema
        assert dict(conn.execute('SELECT status,COUNT(*) FROM board_count_status.statuses GROUP BY status')) == {'ready': 2}


def test_argumentless_mutating_pragma_cannot_write_rw_source(tmp_path):
    path = tmp_path / 'incremental.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
        conn.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY, status TEXT, pad TEXT)')
        conn.executemany('INSERT INTO tasks VALUES (?, ?, ?)',
                         [(str(i), 'ready', 'x' * 2000) for i in range(200)])
        conn.commit()
        conn.execute('DELETE FROM tasks WHERE CAST(id AS INT) >= 100')
        conn.commit()
        pages = conn.execute('PRAGMA page_count').fetchone()[0]
        assert conn.execute('PRAGMA freelist_count').fetchone()[0] > 0
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            conn.execute('PRAGMA incremental_vacuum')
        source = StatusSource()
        source.attach(conn)
        source.build(conn)
        conn.commit()
        with pytest.raises(sqlite3.DatabaseError, match='authorized'):
            conn.execute('PRAGMA incremental_vacuum')
        # The fixture must really permit mutation without the authorizer: a
        # readonly URI or a board without free pages would mask the regression.
        conn.set_authorizer(None)
        assert conn.execute('PRAGMA page_count').fetchone()[0] == pages
        conn.execute('PRAGMA incremental_vacuum').fetchall()
        conn.commit()
        assert conn.execute('PRAGMA page_count').fetchone()[0] < pages


def test_failed_private_mutation_rolls_back_and_entry_rebuilds(board, monkeypatch):
    mod, _, _ = board
    ids = helpers._seed(4)
    assert helpers._counts(mod) == {'ready': 4}
    state = next(iter(board_counts._cached.values()))[2]
    with closing(kbc.connect()) as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (ids[0],))
        conn.commit()
    original = StatusSource.replace

    def failing(self, *args):
        original(self, *args)
        raise sqlite3.OperationalError('injected after private write')

    with monkeypatch.context() as patcher:
        patcher.setattr(StatusSource, 'replace', failing)
        assert helpers._counts(mod) == {}
    assert not board_counts._cached
    assert dict(state[1].keeper.execute('SELECT id,status FROM statuses'))[ids[0]] == 'ready'
    assert helpers._counts(mod) == helpers._exact() == {'ready': 3, 'done': 1}


@pytest.mark.parametrize('reset_kind', ['observer', 'schema', 'full_mark', 'regression', 'older_writer'])
def test_reset_rebuilds_then_delta_stays_exact(board, reset_kind, statements):
    mod, _, _ = board
    ids = helpers._seed(4)
    assert helpers._counts(mod) == {'ready': 4}
    with closing(kbc.connect()) as conn:
        conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (ids[0],))
        reset_sql = {
            'schema': ('CREATE TABLE incidental_schema_change(x)',),
            'full_mark': (
                'UPDATE kanban_activity_revision SET revision=revision+1',
                "UPDATE kanban_task_change SET rev=(SELECT revision FROM kanban_activity_revision) WHERE task_id=''",
            ),
            'regression': ('UPDATE kanban_activity_revision SET revision=1', 'UPDATE kanban_task_change SET rev=1'),
            'older_writer': (
                'DROP TRIGGER kanban_activity_rev_tasks_update',
                '''CREATE TRIGGER kanban_activity_rev_tasks_update AFTER UPDATE ON tasks BEGIN
                    UPDATE kanban_activity_revision SET revision=revision+1; END''',
                "UPDATE tasks SET title='older write'",
            ),
        }
        for sql in reset_sql.get(reset_kind, ()):
            conn.execute(sql)
        conn.commit()
    if reset_kind == 'observer':
        board_rows.clear()
        board_counts.clear()
    statements.clear()
    assert helpers._counts(mod) == helpers._exact() == {'ready': 3, 'blocked': 1}
    assert helpers._whole_table(statements)
    with closing(kbc.connect()) as conn:
        conn.execute('DELETE FROM tasks WHERE id=?', (ids[1],))
        kb.create_task(conn, title='after reset', assignee='w')
        conn.commit()
    assert helpers._counts(mod) == helpers._exact()


def test_legacy_null_status_and_empty_full_are_exact(tmp_path):
    path = tmp_path / 'legacy.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY,status TEXT)')
        conn.executemany('INSERT INTO tasks VALUES (?,?)', [('a', None), ('b', 'ready')])
        conn.commit()
    assert board_counts._query(path) == ({None: 1, 'ready': 1}, None)
    with closing(sqlite3.connect(path)) as conn:
        revision.ensure_revision(conn, ('tasks',))
        conn.commit()
    counts, state = board_counts._query(path)
    assert counts == {None: 1, 'ready': 1} and state is not None
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id='a'")
        conn.execute("DELETE FROM tasks WHERE id='b'")
        conn.commit()
    counts, state = board_counts._query(path, (counts, state))
    assert counts == {'done': 1}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('DELETE FROM tasks')
        conn.commit()
    assert board_counts._query(path, (counts, state))[0] == {}
    assert board_counts._query(path)[0] == {}


def test_full_snapshot_and_later_status_commit_do_not_split_counts_from_source(board, monkeypatch):
    mod, _, _ = board
    ids = helpers._seed(3)
    build = StatusSource.build
    committed = []

    def racing(self, conn):
        if not committed:
            with closing(kbc.connect()) as writer:
                writer.execute("UPDATE tasks SET status='blocked' WHERE id=?", (ids[0],))
                writer.commit()
            committed.append(True)
        return build(self, conn)

    monkeypatch.setattr(StatusSource, 'build', racing)
    assert helpers._counts(mod) == {'ready': 3}
    assert committed
    assert helpers._counts(mod) == helpers._exact() == {'ready': 2, 'blocked': 1}


def test_private_source_allocation_failure_stores_nothing_then_recovers(board, monkeypatch):
    mod, _, _ = board
    helpers._seed(3)
    with monkeypatch.context() as patcher:
        patcher.setattr(StatusSource, 'build', lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError('memory unavailable')))
        assert helpers._counts(mod) == {}
    assert not board_counts._cached
    assert helpers._counts(mod) == {'ready': 3}


def test_dirty_overflow_is_bounded_before_full_fallback(board, monkeypatch, statements):
    mod, _, _ = board
    helpers._seed(4)
    assert helpers._counts(mod) == {'ready': 4}
    with closing(kbc.connect()) as conn:
        conn.execute("UPDATE tasks SET status='blocked'")
        conn.commit()
    monkeypatch.setattr(board_counts, 'DELTA_MAX', 2)
    real = changes.changed_since
    limits = []

    def bounded(*args, **kwargs):
        limits.append(kwargs.get('limit'))
        return real(*args, **kwargs)

    monkeypatch.setattr(changes, 'changed_since', bounded)
    statements.clear()
    assert helpers._counts(mod) == helpers._exact() == {'blocked': 4}
    assert 2 in limits
    assert helpers._whole_table(statements)


def test_clear_releases_private_source(board):
    mod, _, _ = board
    helpers._seed(2)
    helpers._counts(mod)
    source = next(iter(board_counts._cached.values()))[2][1]
    uri = source.uri
    assert list(source.keeper.execute('SELECT status FROM statuses')) == [('ready',), ('ready',)]
    reference = weakref.ref(source)
    del source
    board_counts.clear()
    gc.collect()
    assert reference() is None
    with closing(sqlite3.connect(uri, uri=True)) as empty:
        assert not list(empty.execute("SELECT name FROM sqlite_master WHERE name='statuses'"))
