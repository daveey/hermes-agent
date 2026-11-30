"""A latest-poll endpoint cannot hide intervening non-poll writes (including ABA)."""
import sqlite3
from dataclasses import replace

import pytest

from hermes_cli import kanban_activity_revision as rev
from hermes_cli import kanban_task_change as tc


@pytest.fixture
def board(tmp_path):
    conn = sqlite3.connect(tmp_path / 'board.db')
    conn.executescript('''
        CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT, status TEXT);
        CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);
        CREATE TABLE task_comments(task_id TEXT, body TEXT);
        CREATE TABLE task_links(parent_id TEXT, child_id TEXT);
        CREATE TABLE task_runs(task_id TEXT, result TEXT);
        CREATE TABLE task_chat_links(task_id TEXT, session_id TEXT);
        CREATE TABLE kanban_notify_subs(task_id TEXT, session_id TEXT);
    ''')
    rev.ensure_revision(conn, rev.LOCAL_TABLES)
    conn.execute("INSERT INTO tasks VALUES('a', 'original', 'scheduled')")
    conn.commit()
    yield conn
    conn.close()


def mark(conn, task='a'):
    return conn.execute('SELECT nonpoll_rev FROM kanban_task_change WHERE task_id=?', (task,)).fetchone()[0]


def poll(conn):
    conn.execute("INSERT INTO task_events(task_id,kind,payload) VALUES('a','external_watch','waiting')")


def test_poll_storm_keeps_nonpoll_generation_but_broad_cursor_moves(board):
    before = mark(board)
    _, cursor = tc.changed_since(board, None)
    for _ in range(40):
        poll(board)
    board.commit()
    changed, fresh = tc.changed_since(board, cursor)
    assert changed == {'a'}
    assert fresh is not None and cursor is not None
    assert fresh.revision == cursor.revision + 40
    assert mark(board) == before
    board.execute('BEGIN')
    assert tc.nonpoll_marks(board, {'a', 'missing'}, fresh) == {'a': before}
    board.rollback()


@pytest.mark.parametrize('sql', [
    "UPDATE tasks SET title='temporary' WHERE id='a'",
    "INSERT INTO task_comments VALUES('a','comment')",
    "INSERT INTO task_links VALUES('a','b')",
    "INSERT INTO task_runs VALUES('a','result')",
    "INSERT INTO task_chat_links VALUES('a','chat')",
    "INSERT INTO kanban_notify_subs VALUES('a','chat')",
    "INSERT INTO task_events(task_id,kind,payload) VALUES('a','completed','done')",
    "INSERT INTO task_events(task_id,kind,payload) VALUES('a',NULL,'unknown')",
])
def test_mixed_write_then_poll_never_aliases_poll_only(board, sql):
    before = mark(board)
    board.execute(sql)
    board.execute("UPDATE tasks SET title='original' WHERE id='a'")
    poll(board)
    board.commit()
    assert mark(board) > before


@pytest.mark.parametrize('sql', [
    "UPDATE task_events SET payload='failed'",
    "UPDATE task_events SET task_id='b'",
    'DELETE FROM task_events',
])
def test_poll_mutation_or_delete_is_not_carriable(board, sql):
    poll(board)
    before = mark(board)
    board.execute(sql)
    poll(board)
    board.commit()
    assert mark(board) > before
    if "task_id='b'" in sql:
        assert mark(board, 'b') > before


def test_tombstones_and_both_link_endpoints_survive_later_polls(board):
    before = mark(board)
    board.execute("DELETE FROM tasks WHERE id='a'")
    deleted = mark(board)
    poll(board)
    assert mark(board) == deleted > before
    board.execute("INSERT INTO tasks VALUES('a','original','scheduled')")
    inserted = mark(board)
    board.execute("INSERT INTO task_links VALUES('a','b')")
    linked = mark(board)
    board.execute("UPDATE task_links SET parent_id='c', child_id='d'")
    assert deleted < inserted < linked < mark(board)
    assert mark(board) == mark(board, 'b') == mark(board, 'c') == mark(board, 'd')


def test_rollback_does_not_publish_generation(board):
    before = mark(board)
    board.execute("UPDATE tasks SET title='temporary'")
    assert mark(board) > before
    board.rollback()
    assert mark(board) == before


@pytest.mark.parametrize('table', rev.LOCAL_TABLES)
@pytest.mark.parametrize('op', ['insert', 'update', 'delete'])
def test_every_watched_table_requires_new_epoch(board, table, op):
    name = f'{rev.PREFIX}{table}_{op}'
    sql = board.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
    board.execute(f'DROP TRIGGER {name}')
    board.execute(sql.replace(rev.EPOCH_MARK, '/* kanban-activity-epoch:4 */'))
    board.commit()
    board.execute('BEGIN')
    _, fresh = tc.changed_since(board, None)
    assert fresh is not None  # broad coverage alone cannot certify the narrow generation
    assert tc.nonpoll_marks(board, {'a'}, fresh) is None
    board.rollback()


def test_reader_requires_current_cursor_and_explicit_snapshot(board):
    _, cursor = tc.changed_since(board, None)
    assert cursor is not None
    with pytest.raises(ValueError, match='caller transaction'):
        tc.nonpoll_marks(board, {'a'}, cursor)
    board.execute('BEGIN')
    assert tc.nonpoll_marks(board, {'a'}, replace(cursor, revision=cursor.revision + 1)) is None
    board.rollback()


def test_upgrade_is_idempotent_and_does_not_reset_existing_marks(tmp_path):
    with sqlite3.connect(tmp_path / 'old.db') as conn:
        conn.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT)')
        conn.execute('CREATE TABLE kanban_activity_revision(id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, '
                     'projection_revision INTEGER NOT NULL DEFAULT 0)')
        conn.execute('INSERT INTO kanban_activity_revision VALUES(1,23,23)')
        conn.execute('CREATE TABLE kanban_task_change(task_id TEXT PRIMARY KEY, rev INTEGER NOT NULL)')
        conn.execute("INSERT INTO kanban_task_change VALUES('a',23)")
        conn.commit()
        rev.ensure_revision(conn, rev.LOCAL_TABLES)
        assert mark(conn) == 0
        _, baseline = tc.changed_since(conn, None)
        assert baseline is not None
        conn.execute('BEGIN')
        assert tc.nonpoll_marks(conn, {'a'}, baseline) == {'a': 0}
        conn.rollback()
        conn.execute("INSERT INTO tasks VALUES('a','original')")
        conn.commit()
        before = mark(conn)
        changes = conn.total_changes
        rev.ensure_revision(conn, rev.LOCAL_TABLES)
        assert changes == conn.total_changes
        rev.drop_triggers(conn)
        rev.ensure_revision(conn, rev.LOCAL_TABLES)
        assert mark(conn) == before


@pytest.mark.parametrize('id_column', ['id INTEGER PRIMARY KEY DESC', 'id TEXT PRIMARY KEY', 'id INTEGER'])
def test_nonstandard_primary_keys_cannot_hide_rowid_replacement(tmp_path, id_column):
    with sqlite3.connect(tmp_path / 'odd.db') as conn:
        conn.execute(f'CREATE TABLE task_events({id_column}, task_id TEXT, kind TEXT)')
        rev.ensure_revision(conn, rev.LOCAL_TABLES)
        conn.execute("INSERT INTO task_events(rowid,id,task_id,kind) VALUES(1,11,'a','completed')")
        conn.commit()
        _, cursor = tc.changed_since(conn, None)
        conn.execute("INSERT OR REPLACE INTO task_events(rowid,id,task_id,kind) "
                     "VALUES(1,22,'b','external_watch')")
        conn.commit()
        changed, _ = tc.changed_since(conn, cursor)
        assert changed is tc.FULL
        assert conn.execute('SELECT task_id FROM task_events').fetchall() == [('b',)]


@pytest.mark.parametrize('kind', ['completed', 'external_watch'])
@pytest.mark.parametrize('new_task', ['a', 'b'])
def test_replace_poll_cannot_silently_remove_old_event(board, kind, new_task):
    board.execute('PRAGMA recursive_triggers=OFF')
    board.execute('INSERT INTO task_events VALUES(1,?,?,?)', ('a', kind, 'old'))
    board.commit()
    _, cursor = tc.changed_since(board, None)
    board.execute('INSERT OR REPLACE INTO task_events VALUES(1,?,?,?)', (new_task, 'external_watch', 'new'))
    board.commit()
    changed, fresh = tc.changed_since(board, cursor)
    assert changed is tc.FULL
    assert fresh is not None
    assert board.execute('SELECT payload FROM task_events').fetchone()[0] == 'new'


@pytest.mark.parametrize('index,payload', [
    ('CREATE UNIQUE INDEX event_key ON task_events(payload)', 'old'),
    # Case-differing payloads conflict only under the index's own collation: a guard comparing
    # with the column's BINARY collation would miss this replacement.
    ('CREATE UNIQUE INDEX event_key ON task_events(payload COLLATE NOCASE)', 'OLD'),
    ("CREATE UNIQUE INDEX event_key ON task_events(payload) WHERE kind='external_watch'", 'old'),
    ('CREATE UNIQUE INDEX event_key ON task_events(lower(payload))', 'OLD'),
])
def test_unique_conflict_and_changed_index_refuse_narrow_reuse(board, index, payload):
    board.execute(index)
    board.commit()
    board.execute('BEGIN')
    _, current = tc.changed_since(board, None)
    assert tc.nonpoll_marks(board, {'a'}, current) is None
    board.rollback()
    rev.ensure_revision(board, rev.LOCAL_TABLES)
    board.execute("INSERT INTO task_events VALUES(1,'a','external_watch','old')")
    board.commit()
    _, cursor = tc.changed_since(board, None)
    board.execute("INSERT OR REPLACE INTO task_events VALUES(2,'b','external_watch',?)", (payload,))
    board.commit()
    changed, _ = tc.changed_since(board, cursor)
    assert changed is tc.FULL
    assert board.execute('SELECT task_id FROM task_events').fetchall() == [('b',)]


def test_inserted_poll_aba_still_requires_all_intermediate_payloads(board):
    before = mark(board)
    for state in ('waiting', 'failed', 'waiting'):
        board.execute("INSERT INTO task_events(task_id,kind,payload) VALUES('a','external_watch',?)", (state,))
    board.commit()
    assert mark(board) == before  # a necessary predicate, never a semantic-equality verdict
    assert board.execute('SELECT payload FROM task_events ORDER BY id').fetchall() == [
        ('waiting',), ('failed',), ('waiting',)]


def test_reinstall_keeps_generations_but_requires_full_capture(board):
    _, cursor = tc.changed_since(board, None)
    before = mark(board)
    rev.drop_triggers(board)
    board.execute("UPDATE tasks SET title='temporary'")
    board.execute("UPDATE tasks SET title='original'")
    board.commit()
    rev.ensure_revision(board, rev.LOCAL_TABLES)
    assert mark(board) == before
    changed, fresh = tc.changed_since(board, cursor)
    assert changed is tc.FULL
    board.execute('BEGIN')
    assert tc.nonpoll_marks(board, {'a'}, cursor) is None
    assert tc.nonpoll_marks(board, {'a'}, fresh) == {'a': before}
    board.rollback()


@pytest.mark.parametrize('policy', ['IGNORE', 'ABORT'])
def test_outer_conflict_policy_cannot_swallow_nonpoll_mark(board, policy):
    before = mark(board)
    board.execute(f"INSERT OR {policy} INTO task_comments VALUES('a','new')")
    assert mark(board) > before


@pytest.mark.parametrize('failure', ['column', 'trigger', 'conflict_trigger', 'committed_write'])
def test_unknown_narrow_coverage_or_stale_snapshot_is_refused(board, failure):
    _, old = tc.changed_since(board, None)
    if failure == 'column':
        rev.drop_triggers(board)
        board.execute('ALTER TABLE kanban_task_change DROP COLUMN nonpoll_rev')
    elif failure == 'trigger':
        board.execute('DROP TRIGGER kanban_activity_rev_task_events_update')
    elif failure == 'conflict_trigger':
        board.execute('DROP TRIGGER kanban_activity_rev_task_events_poll_conflict')
    else:
        poll(board)
    board.commit()
    board.execute('BEGIN')
    assert tc.nonpoll_marks(board, {'a'}, old) is None
    board.rollback()
