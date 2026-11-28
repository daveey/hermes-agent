"""Listed-card activity must seek the newest event, not walk its entire history."""
import random
import sqlite3

import pytest

from hermes_cli import kanban_session_activity_card_details as details


def _board():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id TEXT, created_at, kind, run_id);'
                       'CREATE INDEX idx_events_task ON task_events(task_id, created_at);')
    return conn


def _read(conn, ids, monkeypatch):
    for name in ('add_run_machines', 'add_run_models', '_add_blocked_upstream'):
        monkeypatch.setattr(details, name, lambda *_a, **_k: None)
    found = {tid: {'id': tid} for tid in ids}
    details._add_card_details(conn, found, replica=None)
    return found


@pytest.mark.parametrize('stamp', ['increasing', 'tied', 'null'])
def test_activity_read_is_bounded_by_cards_not_event_history(monkeypatch, stamp):
    with _board() as conn:
        conn.executemany('INSERT INTO task_events VALUES (?, ?, ?, ?, ?)',
                         [(i, 'a', {'increasing': i, 'tied': 1, 'null': None}[stamp], 'old', None)
                          for i in range(1, 30001)])
        latest = {'increasing': 40000, 'tied': 1, 'null': None}[stamp]
        conn.execute("INSERT INTO task_events VALUES (30001, 'a', ?, 'completed', 'run')", (latest,))
        conn.execute("INSERT INTO task_events VALUES (30002, 'b', 2, 'created', NULL)")
        old = dict(conn.execute("SELECT *, MAX(created_at) AS at FROM task_events WHERE task_id='a' GROUP BY task_id").fetchone())
        steps = 0

        def progress():
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(progress, 1)
        found = _read(conn, ['a', 'b', 'missing'], monkeypatch)
        conn.set_progress_handler(None, 0)
        assert found['a']['_execution_event'] == {
            key: old[key] for key in ('id', 'run_id', 'created_at', 'kind')}
        assert found['b']['activity_kind'] == 'created'
        assert found['missing'] == {'id': 'missing'}
        assert steps < 1500, steps


@pytest.mark.parametrize('indexed', [True, False])
def test_event_winner_matches_grouped_max_including_ties_and_nulls(monkeypatch, indexed):
    with _board() as conn:
        if not indexed:
            conn.execute('DROP INDEX idx_events_task')
        conn.executemany('INSERT INTO task_events VALUES (?, ?, ?, ?, ?)', [
            (1, 'ties', 9, 'first', 'one'), (2, 'ties', 9, 'second', 'two'),
            (3, 'ties', 1, 'old', None), (4, 'nulls', None, 'first-null', None),
            (5, 'nulls', None, 'last-null', None), (6, 'mixed', 1, 'number', None),
            (7, 'mixed', 'text', 'text', None), (8, 'mixed', None, 'null', None)])
        expected = {row['task_id']: dict(row) for row in conn.execute(
            'SELECT *, MAX(created_at) AS at FROM task_events GROUP BY task_id')}
        found = _read(conn, list(expected), monkeypatch)
        for tid, row in expected.items():
            assert found[tid]['activity_kind'] == row['kind']
            assert found[tid]['activity_at'] == row['at']
            assert found[tid]['_execution_event'] == {
                key: row[key] for key in ('id', 'run_id', 'created_at', 'kind')}


def test_random_histories_match_grouped_oracle(monkeypatch):
    rng = random.Random(47)
    with _board() as conn:
        for rowid in range(1, 3001):
            tid = f't{rng.randrange(40)}'
            conn.execute('INSERT INTO task_events VALUES (?, ?, ?, ?, ?)',
                         (rowid, tid, rng.choice([None, -1, 0, 1, 1.5, 'odd', b'blob']),
                          f'event-{rowid}', f'run-{rowid}'))
        expected = {row['task_id']: dict(row) for row in conn.execute(
            'SELECT *, MAX(created_at) AS at FROM task_events GROUP BY task_id')}
        found = _read(conn, list(expected), monkeypatch)
        for tid, row in expected.items():
            assert found[tid]['activity_at'] == row['at']
            assert found[tid]['_execution_event']['id'] == row['id']


def test_borrowed_wal_snapshot_is_not_reopened(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    with sqlite3.connect(path) as reader, sqlite3.connect(path) as writer:
        reader.row_factory = sqlite3.Row
        reader.executescript('PRAGMA journal_mode=WAL;'
                             'CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id TEXT, created_at, kind, run_id);'
                             'CREATE INDEX idx_events_task ON task_events(task_id, created_at);'
                             "INSERT INTO task_events VALUES (1, 'a', 10, 'before', 'run-before');")
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM task_events').fetchall()
        writer.execute("INSERT INTO task_events VALUES (2, 'a', 20, 'after', 'run-after')")
        writer.commit()
        assert _read(reader, ['a'], monkeypatch)['a']['activity_kind'] == 'before'
        assert reader.in_transaction
        reader.rollback()
        assert _read(reader, ['a'], monkeypatch)['a']['activity_kind'] == 'after'
