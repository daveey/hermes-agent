"""Native SDK socket -> two stores -> seal -> actual isolated Board lease.

Runtime RPC is post-auth direct fixture transport; daemon authentication and
successor execution are exercised separately. No production service/identity.
"""
import json
import os

import anthropic
import httpx
import psutil
import pytest

from gateway.session_kanban import _record_worker_result
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_sync as sync
from hermes_cli import kanban_sync_client as client
from hermes_cli.kanban_db_operator import reopen_done_task
from hermes_cli.kanban_usage_accounting import pending, receipts
from hermes_cli.kanban_usage_inventory import reserve
from tests.agent import test_usage_anthropic as native, test_usage_anthropic_socket as sockets
from tests.gateway import test_worker_usage_receipts as worker_receipts
from tests.hermes_cli import kanban_sync_support as support
from tests.hermes_cli.test_kanban_real_board_delegate import SharedHub
from tests.hermes_cli import test_kanban_usage_real_board as board_support

board_peer = board_support.board_peer
GATEWAY = board_support.GATEWAY
server = sockets.server
two_stores = worker_receipts.two_stores


@pytest.fixture
def running(tmp_path, monkeypatch, board_peer, request):
    _, hub = board_peer
    home = support.kanban_home(tmp_path, monkeypatch)
    support.write_sync_config(home, True)
    path = home / 'kanban.db'
    conn = kbc.connect(path)
    client.ensure_identity(conn, 'default', GATEWAY)
    sync.set_mode(conn, 'primary')
    previous = sync.set_lease_client(client.HubLeaseClient(hub))
    monkeypatch.setattr(client, 'Hub', lambda identity, timeout=None, deadline=None: SharedHub(hub))
    monkeypatch.setattr(client, 'load_identity', lambda: hub.ident)
    try:
        tid = kb.create_task(conn, title='actual Board native socket accounting', assignee='worker', runs_on=[])
        lane = getattr(request, 'param', 'ready')
        if lane == 'review':
            with kbc.write_txn(conn):
                conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        claim = kb.claim_review_task if lane == 'review' else kb.claim_task
        task = claim(conn, tid, ttl_seconds=900, claimer=kb._host_prefix() + 'fixture')
        assert task is not None
        binding = dict(db=str(path), task_id=tid, run_id=task.current_run_id, claim_lock=task.claim_lock, usage_protocol=2)
        execution = dict(execution_id='native-board-execution', generation=0,
                         session_id='native-board-session', pid=os.getpid(), birth=psutil.Process().create_time())
        with kbc.write_txn(conn):
            kb._append_event(conn, tid, 'owner_admitted', {'session_id': execution['session_id']}, run_id=task.current_run_id)
            kb._append_event(conn, tid, 'worker_bound', {'pid': os.getpid(), 'claim_lock': task.claim_lock,
                             'usage_execution': execution}, run_id=task.current_run_id)
            reserve(conn, binding, execution, 1)
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        yield path, binding, execution
    finally:
        sync.set_lease_client(previous)
        conn.close()


@pytest.mark.parametrize('mode', ['exact', 'partial', 'decision'])
def test_native_socket_seal_controls_actual_synced_next_lease(two_stores, server, board_peer, monkeypatch, mode):
    from agent import usage_execution as usage, usage_anthropic as adapter
    _, store, (path, binding, _) = two_stores
    _, hub = board_peer
    endpoint, calls = server
    monkeypatch.setattr(adapter, '_native_endpoint', lambda client: True)
    if mode == 'partial':
        original = native.message
        def partial_message():
            value = original()
            del value['usage']['cache_creation_input_tokens']
            return value
        monkeypatch.setattr(native, 'message', partial_message)
    with anthropic.Anthropic(api_key='fixture', base_url=endpoint,
            http_client=httpx.Client(trust_env=False), max_retries=2) as sdk:
        with usage.execution_scope(store, protocol=2):
            assert sockets.main_call(sdk, monkeypatch).response.content[0].text == 'ok'
        assert sdk.max_retries == 2
    assert len(calls) == 1
    tid = binding['task_id']
    with kbc.connect_closing(path) as conn:
        kb.complete_task(conn, tid, summary='actual native fixture product')
    _record_worker_result(binding, 0, 'actual native fixture product')
    with kbc.connect_closing(path) as conn:
        result = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='worker_result' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0])
        assert result['usage_final'] is (mode != 'partial')
        assert result['usage']['cache_read_tokens'] == 1000
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert bool(pending(conn, tid)) is (mode == 'partial')
        # Completion legitimately ends the renewable spend window; the immutable
        # run-local receipt must still retain every counter after actual feed.
        assert receipts(conn, tid, [binding['run_id']])[binding['run_id']]['cache_read_tokens'] == 1000
        assert reopen_done_task(conn, tid, reason='next native fixture product', actor='fixture') == 'ready'
        if mode == 'decision':
            with kbc.write_txn(conn):
                kb._append_event(conn, tid, 'spend_budget_triaged', {'reason': 'independent retained fixture decision'})
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        before = conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0]
        next_run = kb.claim_task(conn, tid, ttl_seconds=900, claimer=kb._host_prefix() + 'fixture')
        if mode == 'exact':
            assert next_run is not None, (sync.pop_claim_deferral(tid), pending(conn, tid), kb.get_task(conn, tid))
            assert next_run.current_run_id != binding['run_id']
            assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
            client.pull(conn, hub, 'default', observers=True)
            wire = next(row for row in hub.snapshot_page('default', 'tasks')['rows'] if row['id'] == tid)
            assert wire['status'] == 'running'
            assert wire['current_run_uid'] == conn.execute('SELECT uid FROM task_runs WHERE id=?', (next_run.current_run_id,)).fetchone()[0]
        else:
            assert next_run is None
            assert sync.pop_claim_deferral(tid) == ('usage_accounting_pending' if mode == 'partial' else 'decision_pending')
            assert conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0] == before
            healthy = kb.create_task(conn, title='healthy real Board neighbor', assignee='worker', runs_on=[])
            assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
            client.pull(conn, hub, 'default', observers=True)
            assert kb.claim_task(conn, healthy, claimer=kb._host_prefix() + 'fixture') is not None


@pytest.mark.parametrize('running', ['ready', 'review'], indirect=True)
def test_actual_native_missing_result_release_late_lower_bound(running, two_stores, server, board_peer, monkeypatch):
    from agent import usage_execution as usage, usage_anthropic as adapter
    from hermes_cli import kanban_db_dispatch as dispatch
    _, store, (path, binding, _) = two_stores
    _, hub = board_peer
    endpoint, calls = server
    monkeypatch.setattr(adapter, '_native_endpoint', lambda client: True)
    with anthropic.Anthropic(api_key='fixture', base_url=endpoint,
            http_client=httpx.Client(trust_env=False), max_retries=2) as sdk:
        with usage.execution_scope(store, protocol=2):
            assert sockets.main_call(sdk, monkeypatch).response.content[0].text == 'ok'
    assert len(calls) == 1
    tid = binding['task_id']
    with kbc.connect_closing(path) as conn:
        lane = kb._retry_status_for_run(conn, tid, binding['run_id'])
        dispatch._record_task_failure(conn, tid, '', outcome='released', release_claim=True, end_run=True, infrastructure=True)
        with kbc.write_txn(conn):
            kb._append_event(conn, tid, 'released', {'error': None, 'retry_status': 'ready'}, run_id=binding['run_id'])
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        claim = kb.claim_review_task if lane == 'review' else kb.claim_task
        assert kb.get_task(conn, tid).status == lane
        assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='worker_result'", (tid,)).fetchone()
        before = conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0]
        assert pending(conn, tid)
        assert claim(conn, tid) is None
        assert sync.pop_claim_deferral(tid) == 'usage_accounting_pending'
        assert conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0] == before
    # Delayed ORIGINAL owner writer derives counters from committed physical
    # records, not instance/session totals. No provider retry repairs accounting.
    _record_worker_result(binding, 0, 'delayed actual native fixture product')
    with kbc.connect_closing(path) as conn:
        first = receipts(conn, tid, [binding['run_id']])[binding['run_id']]
        assert first['cache_read_tokens'] == 1000
        assert pending(conn, tid), 'released product cannot become a done product from late counters'
        result = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='worker_result' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0])
        assert result['usage_final'] is False
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
    _record_worker_result(binding, 0, 'delayed actual native fixture product')
    with kbc.connect_closing(path) as conn:
        assert receipts(conn, tid, [binding['run_id']])[binding['run_id']] == first
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert claim(conn, tid, claimer=kb._host_prefix() + 'fixture') is None
        assert sync.pop_claim_deferral(tid) == 'usage_accounting_pending'
        assert conn.execute('SELECT count(*) FROM task_runs WHERE task_id=?', (tid,)).fetchone()[0] == before
        wire = next(row for row in hub.snapshot_page('default', 'tasks')['rows'] if row['id'] == tid)
        assert wire['status'] == lane
        healthy = kb.create_task(conn, title='healthy beside native released debt', assignee='worker', runs_on=[])
        assert client.push(conn, hub, 'default', GATEWAY, primary=True).rejected == 0
        client.pull(conn, hub, 'default', observers=True)
        assert kb.claim_task(conn, healthy, claimer=kb._host_prefix() + 'fixture') is not None
    assert len(calls) == 1
