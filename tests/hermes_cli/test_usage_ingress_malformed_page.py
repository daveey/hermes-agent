"""Required pre-begin and malformed seals must retain rows, not abort healthy pages. [daveey]"""
import json
import sqlite3
from dataclasses import asdict, replace

import pytest

from hermes_cli import kanban_db as kb, kanban_db_sync as sync
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_selfwork_local_source import digest, encoded
from hermes_cli.kanban_usage_inventory import reserve
from tests.hermes_cli import test_kanban_usage_ingress as ingress

legacy_running = ingress.legacy_running
running = ingress.running
delivered = ingress.delivered


def _neighbor(task, seq):
    return sync.RemoteChange(seq=seq, table='task_events', uid=sync.uuid7(), op='upsert',
        fields=dict(task_id=task, kind='commented', payload='{"note":"healthy neighbor"}', created_at=1),
        hlc=f'{seq}-0000-source', version=1, origin_gateway='fixture-owner')


def _retained_page(path, task, change):
    neighbor = _neighbor(task, 100)
    with connect_closing(path) as conn:
        sync.apply_remote_changes(conn, [change, neighbor], new_cursor=100, observers=False)
        retained = conn.execute('SELECT wire,reason,observed_at FROM usage_sync_retained WHERE event_uid=?', (change.uid,)).fetchone()
        assert retained and retained[0] == encoded(asdict(change)) and retained[1] == 'invalid'
        original = tuple(retained)
        assert not conn.execute('SELECT 1 FROM task_events WHERE uid=?', (change.uid,)).fetchone()
        assert conn.execute('SELECT 1 FROM task_events WHERE uid=?', (neighbor.uid,)).fetchone()
        assert sync.sync_state(conn)['cursor'] == 100
    # Reopen and duplicate/empty-feed replay cannot lose or promote uncertainty.
    with connect_closing(path) as conn:
        sync.apply_remote_changes(conn, [change], new_cursor=101, observers=False)
        sync.apply_remote_changes(conn, [], new_cursor=102, observers=False)
        rows = conn.execute('SELECT wire,reason,observed_at FROM usage_sync_retained WHERE event_uid=?', (change.uid,)).fetchall()
        assert [tuple(r) for r in rows] == [original]
        assert sync.sync_state(conn)['cursor'] == 102
        assert not conn.execute('SELECT 1 FROM usage_sync_replayed WHERE event_uid=?', (change.uid,)).fetchone()
        from hermes_cli.kanban_usage_ingress_schema import pending
        assert pending(conn, task)
        for lane, claim in [('ready', kb.claim_task), ('review', kb.claim_review_task)]:
            with kb.write_txn(conn):
                conn.execute('UPDATE tasks SET status=?,current_run_id=NULL,claim_lock=NULL WHERE id=?', (lane, task))
            assert claim(conn, task) is None
            assert sync.pop_claim_deferral(task) == 'usage_accounting_pending'
        healthy = kb.create_task(conn, title='independent healthy claim', assignee='default')
        assert kb.claim_task(conn, healthy) is not None


@pytest.mark.parametrize('bad', [10**400, -(10**400)])
def test_huge_cost_partial_retained(delivered, bad):
    path, task, summary, _ = delivered
    _retained_page(path, task, ingress.partial(summary, cost_usd=bad))


@pytest.mark.parametrize('bad', [10**400, -(10**400)])
def test_huge_birth_detail_retained(delivered, bad):
    path, task, _, changes = delivered
    detail = next(c for c in changes if c.fields.get('kind') == 'usage_request_observed')
    value = json.loads(detail.fields['payload'])
    value['execution']['birth'] = bad
    change = replace(detail, uid='malformed-new-detail', fields=dict(detail.fields, payload=json.dumps(value)))
    _retained_page(path, task, change)


@pytest.mark.parametrize('epoch_lost', [False, True])
def test_required_prebegin_result_retains_and_advances_healthy_page(running, epoch_lost):
    path, original, execution = running
    execution = dict(execution, execution_id='admission-worker:ingress-prebegin')
    binding = dict(original, usage_protocol=2)
    with connect_closing(path) as conn, kb.write_txn(conn):
        reserve(conn, binding, execution, 1)
    if epoch_lost:
        from gateway.session_usage_recovery import _recover_board
        _recover_board(binding, execution['session_id'], 2)
    with connect_closing(path) as conn:
        uid = conn.execute('SELECT uid FROM task_runs WHERE id=?', (binding['run_id'],)).fetchone()[0]
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind='usage_execution_started'").fetchone()
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind='usage_execution_unknown'").fetchone()[0] == int(epoch_lost)
    change = sync.RemoteChange(seq=10, table='task_events', uid=sync.uuid7(), op='upsert',
        fields=dict(task_id=binding['task_id'], run_uid=uid, kind='worker_result',
                    payload=json.dumps(dict(usage_no_turn=True, exit_code=1)), created_at=1),
        hlc='1-0000-source', version=1, origin_gateway='fixture-owner')
    _retained_page(path, binding['task_id'], change)
    # Persistent source fence still rejects unsigned summary writes, independently of ingress.
    with connect_closing(path) as conn, kb.write_txn(conn):
        with pytest.raises(sqlite3.IntegrityError, match='usage required reservation needs cumulative seal'):
            kb._append_event(conn, binding['task_id'], 'worker_result', dict(usage_no_turn=True, exit_code=1), run_id=binding['run_id'])


@pytest.mark.parametrize('unknown_only', [False, True])
def test_nonrequired_reservation_and_orphan_unknown_control(running, unknown_only):
    path, binding, execution = running
    with connect_closing(path) as conn, kb.write_txn(conn):
        if unknown_only:
            # Adversarial partial historical witness: no reservation, start or seal.
            # It must not fall through to the ordinary writer or certify a result.
            kb._append_event(conn, binding['task_id'], 'usage_execution_unknown',
                             dict(reason='incomplete_history'), run_id=binding['run_id'])
        else:
            reserve(conn, binding, execution, 1)  # compatibility, NOT required_protocol=2
    with connect_closing(path) as conn:
        uid = conn.execute('SELECT uid FROM task_runs WHERE id=?', (binding['run_id'],)).fetchone()[0]
        change = sync.RemoteChange(seq=10, table='task_events', uid=sync.uuid7(), op='upsert',
            fields=dict(task_id=binding['task_id'], run_uid=uid, kind='worker_result',
                        payload='{"usage_no_turn":true,"exit_code":1}', created_at=1),
            hlc='1-0000-source', version=1, origin_gateway='fixture-owner')
        from hermes_cli.kanban_usage_ingress import _candidate
        assert _candidate(conn, change) is unknown_only
    if unknown_only:
        _retained_page(path, binding['task_id'], change)
    else:
        with connect_closing(path) as conn:
            sync.apply_remote_changes(conn, [change, _neighbor(binding['task_id'], 100)], new_cursor=100, observers=False)
            assert conn.execute('SELECT 1 FROM task_events WHERE uid=?', (change.uid,)).fetchone()
            assert not conn.execute('SELECT 1 FROM usage_sync_retained WHERE event_uid=?', (change.uid,)).fetchone()
            assert sync.sync_state(conn)['cursor'] == 100


@pytest.mark.parametrize('bad', [[], None, 0, 'scalar'])
@pytest.mark.parametrize('kind', ['owner_admitted', 'worker_bound'])
def test_malformed_binding_payload_retains_and_advances_healthy_page(delivered, kind, bad):
    path, task, summary, _ = delivered
    value = json.loads(summary.fields['payload'])
    seal = value['usage_seal']
    next(v for v in seal['bindings'] if v['kind'] == kind)['payload'] = bad
    seal['root_digest'] = digest({k: v for k, v in seal.items() if k != 'root_digest'})
    change = replace(summary, fields=dict(summary.fields, payload=json.dumps(value)))
    _retained_page(path, task, change)


@pytest.mark.parametrize('shape', ['nonobject', 'extra', 'missing'])
def test_malformed_binding_record_shape_is_retained(delivered, shape):
    path, task, summary, _ = delivered
    value = json.loads(summary.fields['payload'])
    seal = value['usage_seal']
    if shape == 'nonobject':
        seal['bindings'][0] = []
    elif shape == 'extra':
        seal['bindings'][0]['extra'] = True
    else:
        del seal['bindings'][0]['payload']
    seal['root_digest'] = digest({k: v for k, v in seal.items() if k != 'root_digest'})
    change = replace(summary, fields=dict(summary.fields, payload=json.dumps(value)))
    _retained_page(path, task, change)
