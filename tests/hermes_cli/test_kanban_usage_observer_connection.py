"""The existing failed-result writer needs real protocol registration, not migration."""
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_usage_protocol as protocol
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_failed_result_observer import connect_existing


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with connect_closing() as conn:
        tid = kb.create_task(conn, title='observer writer accounting compatibility', assignee='default')
        path = kb.kanban_db_path()
        before = list(conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name'))
    return path, tid, [tuple(row) for row in before]


def test_existing_observer_runs_real_claim_without_ddl_or_summary_authority(board):
    path, tid, schema = board
    with connect_existing(path) as conn:
        assert [tuple(row) for row in conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name')] == schema
        task = kb.claim_task(conn, tid)
        assert task is not None
        with kb.write_txn(conn):
            kb._append_event(conn, tid, 'usage_execution_started', {'version': 2}, run_id=task.current_run_id)
        with pytest.raises(sqlite3.DatabaseError, match='usage cumulative seal required'):
            with kb.write_txn(conn):
                kb._append_event(conn, tid, 'worker_result', {
                    'exit_code': 0, 'usage_final': True, 'usage_no_turn': False,
                    'usage': dict(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0),
                }, run_id=task.current_run_id)
        assert not list(conn.execute("SELECT 1 FROM task_events WHERE kind='worker_result'"))
    with sqlite3.connect(path) as old:
        with pytest.raises(sqlite3.OperationalError, match='hermes_usage_protocol'):
            old.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))


@pytest.mark.parametrize('schema_kind', ['predecessor', 'changed', 'partial'])
def test_existing_observer_refuses_schema_upgrade_or_repair(board, schema_kind):
    path, _, _ = board
    with connect_closing(path) as conn:
        if schema_kind == 'predecessor':
            legacy = dict(protocol._legacy_triggers())
            for name, in conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'usage_protocol2_*'").fetchall():
                if name not in legacy:
                    conn.execute('DROP TRIGGER ' + name)
        else:
            conn.execute('DROP TRIGGER usage_protocol2_prebegin_insert')
            if schema_kind == 'changed':
                conn.execute('CREATE TRIGGER usage_protocol2_prebegin_insert BEFORE INSERT ON task_events BEGIN SELECT 1; END')
        before = [tuple(row) for row in conn.execute('SELECT name,sql FROM sqlite_master ORDER BY name')]
    with pytest.raises(sqlite3.DatabaseError, match='usage_protocol_schema_unknown'):
        with connect_existing(path):
            pass
    with sqlite3.connect(path) as raw:
        assert list(raw.execute('SELECT name,sql FROM sqlite_master ORDER BY name')) == before
