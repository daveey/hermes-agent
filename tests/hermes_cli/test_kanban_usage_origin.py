"""Birth-time origin prevents own echoes becoming false custody conflicts."""
from dataclasses import replace
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_db_sync as sync
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_usage_ingress import KINDS_V2, _existing
from hermes_cli.kanban_usage_origin import _KINDS, local_origin
from tests.hermes_cli import test_kanban_usage_journal as journal

running = journal.running


def echo(conn, row, *, origin='fixture-owner', payload=None):
    uid, task, run_uid, kind, raw = row
    return sync.RemoteChange(seq=1, table='task_events', uid=uid, op='upsert',
        fields=dict(task_id=task, run_uid=run_uid, kind=kind, payload=raw if payload is None else payload),
        hlc='1-0000-fixture-owner', version=1, origin_gateway=origin)


def test_original_append_and_exact_own_echo_have_identical_custody(running):
    journal.apply(running, 1, 'begin_execution')
    path, _, _ = running
    with connect_closing(path) as conn:
        row = conn.execute("SELECT e.uid,e.task_id,r.uid,e.kind,e.payload FROM task_events e JOIN task_runs r ON r.id=e.run_id WHERE e.kind='usage_execution_started'").fetchone()
        assert conn.execute('SELECT origin_gateway FROM task_events WHERE uid=?', (row[0],)).fetchone()[0] == 'fixture-owner'
        change = echo(conn, row)
        assert _existing(conn, change, json.loads(row[4])) == 'duplicate'
        assert _existing(conn, replace(change, origin_gateway='different-source'), json.loads(row[4])) == 'conflict'
        assert _existing(conn, change, dict(json.loads(row[4]), sequence=9)) == 'conflict'
        assert KINDS_V2 <= _KINDS
        assert local_origin(conn, 'review_release') is None
        assert local_origin(conn, 'completed') is None


def test_legacy_null_origin_is_not_reauthenticated_by_an_incoming_own_echo(running):
    path, _, _ = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        # Original binding predates fixture identity installation. Preserve it.
        row = conn.execute("SELECT e.uid,e.task_id,r.uid,e.kind,e.payload FROM task_events e JOIN task_runs r ON r.id=e.run_id WHERE e.kind='worker_bound' LIMIT 1").fetchone()
        assert row is not None
        assert conn.execute('SELECT origin_gateway FROM task_events WHERE uid=?', (row[0],)).fetchone()[0] is None
        assert _existing(conn, echo(conn, row), json.loads(row[4])) == 'conflict'
        assert conn.execute('SELECT origin_gateway FROM task_events WHERE uid=?', (row[0],)).fetchone()[0] is None


def test_changing_current_gateway_does_not_rebind_existing_native_events(running):
    journal.apply(running, 1, 'begin_execution')
    path, _, _ = running
    with connect_closing(path) as conn:
        row = conn.execute("SELECT e.uid,e.task_id,r.uid,e.kind,e.payload FROM task_events e JOIN task_runs r ON r.id=e.run_id WHERE e.kind='usage_execution_started'").fetchone()
        sync.set_identity(conn, 'default', 'replacement-source')
        assert local_origin(conn, 'usage_request_started') == 'replacement-source'
        assert _existing(conn, echo(conn, row, origin='replacement-source'), json.loads(row[4])) == 'conflict'
        assert _existing(conn, echo(conn, row), json.loads(row[4])) == 'duplicate'


def test_unsynced_origin_stays_absent_and_rollback_leaves_no_event(tmp_path):
    path = tmp_path / 'ordinary.db'
    with connect_closing(path) as conn:
        assert local_origin(conn, 'worker_result') is None
        task = kb.create_task(conn, title='ordinary original append')
        with pytest.raises(RuntimeError):
            with kb.write_txn(conn):
                kb._append_event(conn, task, 'worker_result', {'exit_code': 1})
                raise RuntimeError('fixture rollback')
        assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='worker_result'", (task,)).fetchone()
