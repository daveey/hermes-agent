"""Execute existing receipt closures against the explicit test-only graph bridge."""
import copy
import json
import sqlite3

import pytest

from tests.persistence.aurora.legacy._bindings import AuroraBindings
from tests.persistence.aurora.legacy._coordination import AuroraCoordination
from tests.persistence.aurora.legacy._worker_executions import AuroraWorkerExecutions
from persistence.core.errors import AuthorityRefusal, FenceStale, PersistenceError
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.workers.delegations import WorkerDelegationDispatch, WorkerDelegationCompletion
from persistence.workers.executions import WorkerTurnLease
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph
CLAIM = dict(epoch=1, execution_id='root', session_id='sid', generation=2)


def seeded(state):
    from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination
    state.local = WorkerGraphCoordination(state.remote, read_only=False)
    state.snapshot['workers']['executions'] = [helpers.execution()]
    return AuroraWorkerExecutions(state.local)


def receipt(repo, handler, *, sequence=1, operation='effect', payload=None, **claim):
    return repo._apply_receipt(**(CLAIM | claim), sequence=sequence, operation=operation,
                               payload={} if payload is None else payload, handlers={operation: handler})


def effect(conn, sid, payload):
    assert sid == 'sid'
    conn.execute('INSERT INTO state_meta VALUES(?,?)', ('effect', json.dumps(payload)))
    conn.execute("INSERT INTO coordination VALUES('state_meta','legacy',?)", (json.dumps('opaque'),))
    return {'accepted': payload}


def test_real_receipt_effect_replay_digest_sequence_and_finish(owned_graph):
    state = owned_graph
    repo = seeded(state)
    result = receipt(repo, effect, payload={'value': '🌊'})
    assert result == {'accepted': {'value': '🌊'}}
    assert state.reads == state.replaces == 1
    sent = state.requests[-1][1]
    assert sent['authority']['epochs'] == [dict(singleton=1, epoch=1, instance_id='aurora-local')]
    assert sent['authority']['receipts'] == [dict(key='effect', value='{"value": "\\ud83c\\udf0a"}')]
    assert sent['metadata']['entries'] == [dict(key='legacy', value='opaque')]
    row = sent['workers']['executions'][0]
    assert row['last_sequence'] == 1 and row['status'] == 'running'
    stored = sent['workers']['receipts'][0]
    assert stored['execution_id'] == 'root' and stored['sequence'] == 1
    assert json.loads(stored['result_json']) == result
    assert receipt(repo, lambda *a: pytest.fail('handler reran'), payload={'value': '🌊'}) == result
    for seq, payload, reason in [(1, {'value': 'changed'}, 'admission_conflict'), (3, {}, 'invalid_params')]:
        before = copy.deepcopy(state.snapshot)
        with pytest.raises(AuthorityRefusal) as error:
            receipt(repo, effect, sequence=seq, payload=payload)
        assert error.value.reason == reason and state.snapshot == before
    repo.finish(**CLAIM, sequence=2)
    assert state.snapshot['workers']['executions'][0]['status'] == 'terminal'
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == 2
    assert len(state.snapshot['workers']['receipts']) == 2
    assert repo.finish(**CLAIM, sequence=2) is None  # exact finish replay
    with pytest.raises(AuthorityRefusal) as error:
        receipt(repo, effect, sequence=3)
    assert error.value.reason == 'stale_generation'


@pytest.mark.parametrize('claim,reason', [
    ({'epoch': 0}, 'fence'), ({'epoch': 1}, 'fence'),
    ({'execution_id': 'absent', 'epoch': 2}, 'not_found'),
    ({'session_id': 'foreign', 'epoch': 2}, 'permission_denied'),
    ({'generation': 3, 'epoch': 2}, 'stale_generation'),
    ({'epoch': 3}, 'stale_epoch'),
])
def test_real_receipt_epoch_assignment_generation(owned_graph, claim, reason):
    state = owned_graph
    repo = seeded(state)
    state.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=2, instance_id='test')]
    state.snapshot['workers']['executions'][0]['owner_epoch'] = 2
    before = copy.deepcopy(state.snapshot)
    with pytest.raises((AuthorityRefusal, FenceStale)) as error:
        receipt(repo, lambda *a: pytest.fail('handler reached'), **claim)
    if reason != 'fence':
        assert error.value.reason == reason
    assert state.snapshot == before and state.replaces == 0


def test_real_finish_retires_descendants_and_compacts_receipts_atomically(owned_graph):
    state = owned_graph
    repo = seeded(state)
    state.snapshot['workers']['executions'] += [helpers.execution('root/child:c', 'child'),
                                              helpers.execution('root/child:c/child:g', 'grand'),
                                              helpers.execution('unrelated', 'other')]
    repo._apply_receipt(**(CLAIM | dict(execution_id='root/child:c', session_id='child')), sequence=1,
                        operation='owned', payload={}, handlers={'owned': lambda *a: {'messages': ['private']}})
    repo.finish(**CLAIM, sequence=1)
    sent = state.requests[-1][1]['workers']
    assert [(r['execution_id'], r['status']) for r in sent['executions']] == [
        ('root', 'terminal'), ('root/child:c', 'terminal'), ('root/child:c/child:g', 'terminal'), ('unrelated', 'registered')]
    assert json.loads(sent['receipts'][0]['result_json']) != {'messages': ['private']}
    with pytest.raises(AuthorityRefusal) as error:
        repo._apply_receipt(**(CLAIM | dict(execution_id='root/child:c', session_id='child')), sequence=1,
                            operation='owned', payload={}, handlers={'owned': lambda *a: pytest.fail('retired replay')})
    assert error.value.reason == 'stale_generation'


@pytest.mark.parametrize('failure', [RuntimeError, KeyboardInterrupt, sqlite3.IntegrityError])
def test_real_receipt_rolls_back_handler_epoch_and_receipt_failure(owned_graph, failure):
    state = owned_graph
    repo = seeded(state)
    before = copy.deepcopy(state.snapshot)

    def failing(conn, sid, payload):
        effect(conn, sid, payload)
        raise failure('owned failure after effect')
    with pytest.raises((failure, PersistenceError)):
        receipt(repo, failing)
    assert state.snapshot == before and state.replaces == 0
    assert receipt(repo, effect) == {'accepted': {}}


def test_receipt_insert_check_failure_rolls_back_all_domains(owned_graph):
    state = owned_graph
    repo = seeded(state)
    before = copy.deepcopy(state.snapshot)

    def duplicate(conn, sid, payload):
        effect(conn, sid, payload)
        conn.execute("INSERT INTO worker_receipts VALUES('root',1,'collision','{}')")
        return {}
    with pytest.raises(PersistenceError):
        receipt(repo, duplicate)
    assert state.snapshot == before and state.replaces == 0
    receipt(repo, effect)


def test_real_ordinary_and_receipted_turn_and_compression_locks(owned_graph):
    state = owned_graph
    repo = seeded(state)
    coord = AuroraCoordination.for_worker_graph(state.local)
    assert coord.try_acquire_turn_lease(session_id='sid', holder='ordinary')
    assert coord.refresh_turn_lease(session_id='sid', holder='ordinary')
    assert state.snapshot['workers']['turn_leases'][0]['holder'] == 'ordinary'
    coord.release_turn_lease(session_id='sid', holder='ordinary')
    assert not state.snapshot['workers']['turn_leases']
    assert coord.try_acquire_compression_lock(session_id='sid', holder='ordinary')
    assert coord.refresh_compression_lock(session_id='sid', holder='ordinary')
    assert coord.get_compression_lock_holder(session_id='sid') == 'ordinary'
    coord.release_compression_lock(session_id='sid', holder='ordinary')
    assert not state.snapshot['workers']['compression_locks']
    lease = WorkerTurnLease(holder='receipted', ttl_seconds=60)
    assert repo.acquire_turn_lease(**CLAIM, sequence=1, lease=lease)
    assert repo.renew_turn_lease(**CLAIM, sequence=2, lease=lease)
    repo.cleanup_turn_lease(**CLAIM, sequence=3, target_session_id='sid', holder='receipted')
    assert repo.acquire_compression_lock(**CLAIM, sequence=4, lease=lease)
    assert repo.renew_compression_lock(**CLAIM, sequence=5, lease=lease)
    repo.cleanup_compression_lock(**CLAIM, sequence=6, target_session_id='sid', holder='receipted')
    assert not state.snapshot['workers']['turn_leases']
    assert not state.snapshot['workers']['compression_locks']
    assert len(state.snapshot['workers']['receipts']) == 6


def test_real_delegation_dispatch_complete_existing_pair(owned_graph):
    state = owned_graph
    repo = seeded(state)
    dispatch = WorkerDelegationDispatch(delegation_id='d', task={}, dispatched_at=1.0,
                                        session_key='key', parent_session_id='sid',
                                        origin_ui_session_id='sid', origin_session_id='sid')
    repo.dispatch_delegation(**CLAIM, sequence=1, dispatch=dispatch, worker_pid=123,
                             worker_birth=1.0, owner_started_at=None)
    sent = state.requests[-1][1]
    assert len(sent['ledger']['delegations']) == 1
    assert sent['ledger']['delegations'][0]['owner_execution_id'] == 'root'
    assert sent['workers']['executions'][0]['last_sequence'] == 1
    completion = WorkerDelegationCompletion(event=dict(type='async_delegation', delegation_id='d',
        status='completed', completed_at=2.0, session_key='key', parent_session_id='sid',
        origin_ui_session_id='sid', origin_session_id='sid'), result={'answer': 7})
    repo.complete_delegation(**CLAIM, sequence=2, completion=completion, worker_pid=123, worker_birth=1.0)
    row = state.snapshot['ledger']['delegations'][0]
    assert row['state'] == 'completed' and json.loads(row['result_json']) == {'answer': 7}
    assert len(state.snapshot['workers']['receipts']) == 2
    assert state.snapshot['ledger']['subagents'] == []
    assert all(path.endswith(('worker-graph/read', 'worker-graph/replace')) for path, _ in state.requests)


def test_real_receipt_unknown_outcome_no_automatic_replay(owned_graph):
    state = owned_graph
    repo = seeded(state)
    state.replace_reply = (0, b'')
    with pytest.raises(PersistenceError):
        receipt(repo, effect, payload={'once': True})
    assert state.reads == state.replaces == 1
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == 1
    assert len(state.snapshot['workers']['receipts']) == 1
    state.replace_reply = None
    assert receipt(repo, lambda *a: pytest.fail('committed handler replayed'), payload={'once': True}) == {
        'accepted': {'once': True}}


def test_real_receipt_conflict_rechecks_epoch_before_handler(owned_graph):
    state = owned_graph
    repo = seeded(state)

    def competing(s, body):
        del body
        if s.replaces == 1:
            s.snapshot['revisions']['authority'] += 1
            s.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=2, instance_id='competitor')]
    state.before_replace = competing
    with pytest.raises(FenceStale):
        receipt(repo, effect)
    assert state.reads == 2 and state.replaces == 1
    assert state.snapshot['authority']['receipts'] == []
    assert state.snapshot['metadata']['entries'] == []
    assert state.snapshot['workers']['receipts'] == []
    assert state.snapshot['workers']['executions'][0]['last_sequence'] == 0


def test_real_receipt_cancel_after_insert_rolls_back(owned_graph, monkeypatch):
    from tests.persistence.aurora.legacy import _worker_graph as graph
    from tests.persistence.aurora.legacy._worker_graph_sql import Connection
    original = sqlite3.connect

    class CancelAfterInsert(Connection):
        def execute(self, sql, parameters=()):
            result = super().execute(sql, parameters)
            if sql.startswith('INSERT INTO worker_receipts(execution_id, sequence, payload_digest, result_json)'):
                raise KeyboardInterrupt('after receipt insertion')
            return result

    def connect(path, *args, **kwargs):
        kwargs['factory'] = CancelAfterInsert
        return original(path, *args, **kwargs)
    monkeypatch.setattr(graph.sqlite3, 'connect', connect)
    repo = seeded(owned_graph)
    before = copy.deepcopy(owned_graph.snapshot)
    with pytest.raises(KeyboardInterrupt):
        receipt(repo, effect)
    assert owned_graph.snapshot == before and owned_graph.replaces == 0
    monkeypatch.setattr(graph.sqlite3, 'connect', original)
    assert receipt(repo, effect) == {'accepted': {}}


def test_real_raw_first_and_legacy_fallback_in_single_cut(owned_graph):
    state = owned_graph
    from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination
    bindings = AuroraBindings(WorkerGraphCoordination(state.remote, read_only=False))
    # list_lineages is the existing closure that reads raw AND legacy in one
    # callback; no separate metadata/authority reads are issued by the bridge.
    state.snapshot['authority']['receipts'] = [
        dict(key=POLICY_PREFIX+'raw', value=json.dumps(dict(session_id='raw', lineage=['raw', 'child']))),
        dict(key=POLICY_PREFIX+'same', value=json.dumps(dict(session_id='same', lineage=['raw-wins']))),
    ]
    state.snapshot['metadata']['entries'] = [
        dict(key=POLICY_PREFIX+'same', value=json.dumps(dict(session_id='same', lineage=['legacy-loses']))),
        dict(key=POLICY_PREFIX+'legacy', value=json.dumps(dict(session_id='legacy', lineage=['legacy']))),
    ]
    found = bindings.list_lineages()
    assert [(r.owner, r.lineage) for r in found] == [
        ('raw', ('raw', 'child')), ('same', ('raw-wins',)), ('legacy', ('legacy',))]
    assert state.reads == 1 and state.replaces == 0