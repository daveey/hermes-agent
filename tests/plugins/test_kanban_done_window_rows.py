"""Exact done-window inventory with bounded SQLite/Python row hand-offs."""
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from plugins.kanban.dashboard import board_event_history as history
from plugins.kanban.dashboard import board_read
from plugins.kanban.dashboard.board_incremental import rank_key


class _Cursor(sqlite3.Cursor):
    rows = 0

    def fetchall(self):
        rows = super().fetchall()
        type(self).rows += len(rows)
        return rows


class _Conn(sqlite3.Connection):
    def cursor(self, factory=_Cursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)


def _db():
    conn = sqlite3.connect(':memory:', factory=_Conn)
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, completed_at, '
                 'tenant TEXT, workflow_template_id TEXT, current_step_key TEXT)')
    return conn


def _filters(**kwargs):
    return dict(tenant=kwargs.get('tenant'), include_archived=kwargs.get('include_archived', False),
                workflow_template_id=kwargs.get('workflow_template_id'),
                current_step_key=kwargs.get('current_step_key'))


def _oracle(conn, filters, limit):
    # Literal pre-change narrow read and completion normalization; no packed helper.
    raw = kb.list_task_rows(conn, status='done', columns='rowid AS _rowid, id, completed_at',
                            order_by='completed-desc', **filters)
    ids = frozenset(kb._lossy_text(row['id']) for row in raw)
    ranked = sorted(((kb._lossy_text(row['id']), kb._to_epoch(kb._lossy_text(row['completed_at'])),
                      row['_rowid']) for row in raw), key=lambda row: rank_key(row[:2]))
    cap = int(limit or 0)
    window = tuple(row[:2] for row in ranked[:cap]) if cap > 0 else ()
    if 0 < cap < len(raw):
        keep = [row[2] for row in ranked[:cap]]
        return f"status != 'done' OR rowid IN ({','.join('?' * len(keep))})", keep, len(raw), ids, window
    return '', [], len(raw), ids, window


def test_done_window_does_not_step_the_entire_done_history():
    if not history.ORDERED_AGGREGATES:
        pytest.skip('old SQLite keeps the literal reader')
    with _db() as conn:
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [(f't-{i:05}', 'done', i, 'a', 'w', 's') for i in range(3000)])
        expected = _oracle(conn, _filters(), 100)
        _Cursor.rows = 0
        assert board_read._done_state(conn, _filters(), 100) == expected
        assert _Cursor.rows <= 1  # not one GIL hand-off per hidden done card


@pytest.mark.parametrize('limit', [0, 1, 4, 100])
@pytest.mark.parametrize('filters', [_filters(), _filters(tenant='a'), _filters(workflow_template_id='w'),
                                    _filters(current_step_key='s'), _filters(include_archived=True)])
def test_legacy_rank_types_filters_and_counts_are_unchanged(limit, filters):
    with _db() as conn:
        values = [None, 0, 10, '2026-11-29T23:42:33+00:00', 'not-a-stamp', 1.5, b'2025-01-01',
                  'line\nbreak\x00', 2**62]
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [(f't-{i}', 'done', value, 'a' if i % 2 else 'b',
                           'w' if i % 3 else 'x', 's' if i % 2 else 'z') for i, value in enumerate(values)]
                         + [('running', 'running', 999, 'a', 'w', 's'),
                            ('archived', 'archived', 999, 'a', 'w', 's')])
        assert board_read._done_state(conn, filters, limit) == _oracle(conn, filters, limit)


def test_inventory_is_fresh_after_same_id_edit_delete_and_backfill():
    with _db() as conn:
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [('a', 'done', 10, 'a', 'w', 's'), ('b', 'done', 20, 'a', 'w', 's')])
        for sql in [None, "UPDATE tasks SET completed_at=30 WHERE id='a'", "DELETE FROM tasks WHERE id='a'",
                    "INSERT INTO tasks VALUES ('a','done',40,'a','w','s')"]:
            if sql:
                conn.execute(sql)
            assert board_read._done_state(conn, _filters(), 1) == _oracle(conn, _filters(), 1)


def test_unusual_text_factory_keeps_literal_read():
    with _db() as conn:
        conn.text_factory = bytes
        conn.execute("INSERT INTO tasks VALUES ('a','done',20,'a','w','s')")
        assert board_read._done_state(conn, _filters(), 1) == _oracle(conn, _filters(), 1)


@pytest.mark.parametrize('value', [None, '2026-11-29T23:42:33Z', '10', 'not-a-stamp', 'x\n\x00é', -(2**63), 2**63-1])
def test_packed_values_match_literal_inventory(value):
    with _db() as conn:
        conn.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?)', ('é\n\x00', 'done', value, 'a', 'w', 's'))
        expected = _oracle(conn, _filters(), 1)
        _Cursor.rows = 0
        assert board_read._done_state(conn, _filters(), 1) == expected
        if history.ORDERED_AGGREGATES:
            assert _Cursor.rows == 1


def test_empty_inventory_and_old_engine_fallback(monkeypatch):
    with _db() as conn:
        assert board_read._done_state(conn, _filters(), 1) == _oracle(conn, _filters(), 1)
        conn.execute("INSERT INTO tasks VALUES ('a','done',20,'a','w','s')")
        monkeypatch.setattr(history, 'ORDERED_AGGREGATES', False)
        monkeypatch.setattr(history, 'row_text', lambda *args: pytest.fail('old engine cannot aggregate'))
        assert board_read._done_state(conn, _filters(), 1) == _oracle(conn, _filters(), 1)


def test_non_utf8_text_uses_the_literal_text_factory():
    with _db() as conn:
        conn.text_factory = kb._lossy_text
        conn.execute("INSERT INTO tasks VALUES (CAST(x'ff' AS TEXT),'done',20,'a','w','s')")
        assert board_read._done_state(conn, _filters(), 1) == _oracle(conn, _filters(), 1)


def test_packed_inventory_preserves_literal_sql_order():
    with _db() as conn:
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [('a', 'done', 20, 'a', 'w', 's'), ('b', 'done', '20', 'a', 'w', 's')])
        expected = [dict(row) for row in kb.list_task_rows(
            conn, status='done', columns='rowid AS _rowid, id, completed_at',
            order_by='completed-desc', **_filters())]
        assert board_read._done_rows(conn, _filters()) == expected


def test_aggregate_length_refusal_keeps_complete_literal_inventory():
    with _db() as conn:
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [(f't-{i:05}', 'done', i, 'a', 'w', 's') for i in range(30)])
        expected = _oracle(conn, _filters(), 3)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 400)
        assert board_read._done_state(conn, _filters(), 3) == expected


@pytest.mark.skipif(not history.ORDERED_AGGREGATES, reason='old SQLite keeps the literal reader')
@pytest.mark.parametrize('limit', [0, 1, 2, 100])
@pytest.mark.parametrize('filters', [_filters(tenant='a'), _filters(workflow_template_id='w'),
                                    _filters(current_step_key='s'),
                                    _filters(tenant='a', workflow_template_id='w', current_step_key='s')])
def test_filters_reach_the_packed_read(limit, filters):
    # No real/blob values: this must test the packed path, not the fallback.
    with _db() as conn:
        values = [None, 0, 10, '2026-11-29T23:42:33+00:00', 'not-a-stamp', 7, '20', 2**62]
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [(f't-{i}', 'done', value, 'a' if i % 2 else 'b',
                           'w' if i % 3 else 'x', 's' if i % 2 else 'z') for i, value in enumerate(values)])
        expected = _oracle(conn, filters, limit)
        _Cursor.rows = 0
        assert board_read._done_state(conn, filters, limit) == expected
        assert _Cursor.rows == 1


def test_transforming_text_factory_keeps_literal_read():
    with _db() as conn:
        conn.text_factory = lambda raw: raw.decode('utf-8').upper()
        conn.execute("INSERT INTO tasks VALUES ('abc','done','x',NULL,NULL,NULL)")
        expected = _oracle(conn, _filters(), 1)
        assert 'ABC' in expected[3]
        assert board_read._done_state(conn, _filters(), 1) == expected


def test_encoded_surrogate_uses_the_literal_text_factory():
    with _db() as conn:
        conn.text_factory = kb._lossy_text
        conn.execute("INSERT INTO tasks VALUES (CAST(x'eda080' AS TEXT),'done',20,'a','w','s')")
        expected = _oracle(conn, _filters(), 1)
        assert expected[3] == frozenset({'\ufffd\ufffd\ufffd'})
        assert board_read._done_state(conn, _filters(), 1) == expected


def test_strict_str_factory_still_raises_on_invalid_text():
    with _db() as conn:
        conn.execute("INSERT INTO tasks VALUES (CAST(x'ff' AS TEXT),'done',20,'a','w','s')")
        with pytest.raises(sqlite3.OperationalError):
            _oracle(conn, _filters(), 1)
        with pytest.raises(sqlite3.OperationalError):
            board_read._done_state(conn, _filters(), 1)


def test_packed_order_is_the_literal_order_for_mixed_types():
    with _db() as conn:
        conn.executemany('INSERT INTO tasks VALUES (?,?,?,?,?,?)',
                         [('a', 'done', 30, 'a', 'w', 's'), ('b', 'done', None, 'a', 'w', 's'),
                          ('c', 'done', '20', 'a', 'w', 's'), ('d', 'done', 20, 'a', 'w', 's'),
                          ('e', 'done', 20, 'a', 'w', 's')])
        expected = [dict(row) for row in kb.list_task_rows(
            conn, status='done', columns='rowid AS _rowid, id, completed_at',
            order_by='completed-desc', **_filters())]
        assert board_read._done_rows(conn, _filters()) == expected


def test_real_board_connection_takes_the_packed_read(tmp_path, monkeypatch):
    from pathlib import Path
    from hermes_cli import kanban_db_connect

    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    conn = kanban_db_connect.connect()
    try:
        assert conn.text_factory is kb._lossy_text
        ids = [kb.create_task(conn, title=f'card {i}') for i in range(5)]
        for n, tid in enumerate(ids[:4]):
            conn.execute("UPDATE tasks SET status='done', completed_at=? WHERE id=?", (1000 + n, tid))
        conn.commit()
        filters = _filters()
        expected = _oracle(conn, filters, 2)
        assert expected[2] == 4
        rows = board_read._done_rows(conn, filters)
        assert isinstance(rows[0], dict) and len(rows) == 4
        calls = []
        real = kb.list_task_rows
        monkeypatch.setattr(kb, 'list_task_rows', lambda *a, **k: calls.append(k['columns']) or real(*a, **k))
        assert board_read._done_state(conn, filters, 2) == expected
        assert len(calls) == 1 and 'group_concat' in calls[0]
    finally:
        conn.close()
