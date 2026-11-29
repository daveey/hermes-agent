"""Postcommit maintenance is work even when a prefix has no task hooks."""
import json
import sqlite3
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_source_refusal_block as blocks
from hermes_cli import kanban_sync_apply_budget as budget
from hermes_cli import kanban_sync_apply_receipts as receipts
from hermes_cli import kanban_sync_apply_worker as worker
from hermes_cli import kanban_wake_check as checks
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli import test_kanban_sync_apply_worker as helpers
from tests.hermes_cli.test_kanban_sync_apply import _ch, _task_fields
from tests.hermes_cli.test_kanban_sync_apply_receipts import seed, lose_committed_ack, TASK
from tests.hermes_cli.test_kanban_awaited_card_wake import _park

database = helpers.database


@pytest.mark.parametrize('isolated', [False, True])
def test_run_only_source_followup(database, monkeypatch, isolated):
    sync.set_mode(database, 'primary')
    sync.apply_remote_changes(database, [
        _ch(1, 'tasks', TASK, _task_fields(status='ready')),
        _ch(2, 'task_runs', 'run-A', {'task_id': TASK, 'status': 'running', 'profile': 'worker', 'started_at': 5}),
    ], new_cursor=2, observers=False)
    blocks._ensure_schema(database)
    database.execute('INSERT INTO kanban_source_blocks(run_uid,task_id,refusal,created_at) VALUES(?,?,?,?)',
                     ('run-A', TASK, json.dumps({'code': 'remote_drift', 'detail': 'probe', 'evidence': {}}), int(time.time())))
    calls = []
    monkeypatch.setattr(blocks, 'block', lambda conn, task_id, refusal: calls.append(task_id) or True)
    change = _ch(3, 'task_runs', 'run-A', {'task_id': TASK, 'ended_at': 10, 'outcome': 'released',
                                        'metadata': '{"unused_grant":true}'}, version=2)
    if isolated:
        with worker.isolated_apply():
            budget.apply_page(database, [change], new_cursor=3)
    else:
        budget.apply_page(database, [change], new_cursor=3)
    assert database.execute('SELECT ended_at FROM task_runs WHERE uid=?', ('run-A',)).fetchone()[0] == 10
    assert calls == [TASK]
    assert not receipts.pending(database)


def test_interrupted_scheduling_query_retains_custody(database, monkeypatch):
    seed(database)
    previous = sync.set_lease_client(support.FakeLeaseClient())
    try:
        owner = _park(database, f'hermes kanban wait-check task {TASK}')
        due = int(time.time()) + 900
        lose_committed_ack(database, monkeypatch, observers=False)
        path = Path(database.execute('PRAGMA database_list').fetchone()[2])
        with kbc.connect_closing(path) as target:
            with kbc.write_txn(database):
                database.execute('UPDATE task_wake_checks SET next_at=? WHERE task_id=?', (due, owner))
            target.set_progress_handler(lambda: 1, 1)
            try:
                with receipts.delivery_target(target), pytest.raises(sqlite3.OperationalError, match='interrupted'):
                    receipts.recover(database)
            finally:
                target.set_progress_handler(None, 0)
            assert checks.get_state(database, owner)['next_at'] == due
            assert receipts.pending(database)
            with receipts.delivery_target(target):
                receipts.recover(database)
            assert checks.get_state(database, owner)['next_at'] < due
            assert not receipts.pending(database)
    finally:
        sync.set_lease_client(previous)
