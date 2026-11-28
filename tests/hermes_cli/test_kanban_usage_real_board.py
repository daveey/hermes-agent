"""Actual isolated Board leases/feed with accounting debt, not a fake service."""
import os
from types import SimpleNamespace

import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_sync as sync
from hermes_cli import kanban_db_dispatch as dispatch, kanban_sync_client as client
from hermes_cli.kanban_usage_accounting import pending
from hermes_cli.kanban_spend_budget import spend
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli import test_kanban_real_board_failure as bridge_support
from tests.hermes_cli.test_kanban_real_board_delegate import SharedHub

board_peer = bridge_support.board_peer
GATEWAY = 'failure-fixture'


@pytest.mark.parametrize('lane', ['ready', 'review'])
def test_captured_release_actual_board_lease_refuses_until_receipt(tmp_path, monkeypatch, board_peer, lane):
    """Actual lease/refusal/recovery; legacy fixture, not protocol2 SDK proof."""
    _, hub = board_peer
    home = support.kanban_home(tmp_path, monkeypatch)
    support.write_sync_config(home, True)
    conn = kbc.connect(home / 'kanban.db')
    client.ensure_identity(conn, 'default', GATEWAY)
    sync.set_mode(conn, 'primary')
    previous = sync.set_lease_client(client.HubLeaseClient(hub))
    monkeypatch.setattr(client, 'Hub', lambda identity, timeout=None, deadline=None: SharedHub(hub))
    monkeypatch.setattr(client, 'load_identity', lambda: hub.ident)
    try:
        tid = kb.create_task(conn, title='isolated captured missing-result accounting', assignee='worker', runs_on=[])
        if lane == 'review':
            with kbc.write_txn(conn):
                conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        claim = kb.claim_task if lane == 'ready' else kb.claim_review_task
        task = claim(conn, tid, ttl_seconds=900, claimer=kb._host_prefix() + 'fixture')
        assert task is not None
        context = dict(db=str(home / 'kanban.db'), task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock)
        with kbc.write_txn(conn):
            kb._append_event(conn, tid, 'owner_admitted', {'session_id': 'actual-board-usage-fixture'}, run_id=task.current_run_id)
            kb._append_event(conn, tid, 'worker_bound', {'pid': os.getpid(), 'claim_lock': task.claim_lock}, run_id=task.current_run_id)
        dispatch._record_task_failure(conn, tid, '', outcome='released', release_claim=True, end_run=True, infrastructure=True)
        with kbc.write_txn(conn):
            kb._append_event(conn, tid, 'released', {'error': None, 'retry_status': 'ready'}, run_id=task.current_run_id)
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        before = conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0]
        assert pending(conn, tid)
        assert claim(conn, tid) is None
        assert sync.pop_claim_deferral(tid) == 'usage_accounting_pending'
        assert conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0] == before
        assert kb.get_task(conn, tid).status == lane
        healthy = kb.create_task(conn, title='healthy actual Board neighbor', assignee='worker', runs_on=[])
        parent = kb.create_task(conn, title='unfinished actual Board dependency', assignee='worker', runs_on=[])
        child = kb.create_task(conn, title='dependency-held actual Board neighbor', assignee='worker', runs_on=[], parents=[parent])
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert kb.claim_task(conn, healthy, claimer=kb._host_prefix() + 'fixture') is not None
        assert kb.claim_task(conn, child, claimer=kb._host_prefix() + 'fixture') is None
        with kbc.write_txn(conn):
            kb._append_event(conn, tid, 'worker_result', {'exit_code': 1, 'usage_final': False}, run_id=context['run_id'])
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert claim(conn, tid) is None
        assert sync.pop_claim_deferral(tid) == 'usage_accounting_pending'
        # Explicit legacy fixture counters through the real result writer. Not
        # a claim that arbitrary production/session counters can settle v2 debt.
        agent = SimpleNamespace(session_input_tokens=20, session_output_tokens=4,
                                session_cache_read_tokens=1000, session_cache_write_tokens=0)
        session_kanban._record_worker_result(context, 0, '', agent=agent, extra={'continuable': True})
        assert pending(conn, tid), 'continuable result cannot seal accounting'
        session_kanban._record_worker_result(context, 0, '', agent=agent)
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert pending(conn, tid) == []
        assert spend(conn, tid).tokens['cache_read_tokens'] == 1000
        result = claim(conn, tid, ttl_seconds=900, claimer=kb._host_prefix() + 'fixture')
        assert result is not None and result.current_run_id != context['run_id']
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        task_wire = next(row for row in hub.snapshot_page('default', 'tasks')['rows'] if row['id'] == tid)
        assert task_wire['status'] == 'running'
        assert task_wire['current_run_uid'] == conn.execute('SELECT uid FROM task_runs WHERE id=?', (result.current_run_id,)).fetchone()[0]
    finally:
        sync.set_lease_client(previous)
        conn.close()
