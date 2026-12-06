"""Pure row transitions preserve the existing assignment/receipt atomic unit."""
from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest

from persistence.aurora.coordination_cp import worker_state as rows
from persistence.aurora.coordination_cp.transaction import GraphSnapshot
from persistence.core.errors import AuthorityRefusal, FenceStale
from persistence.core.fences import AuthorityEpoch, ExecutionGeneration
from persistence.core.identity import SessionId
from persistence.workers.executions import WorkerExecutionId, WorkerKind, WorkerStatus
from persistence.workers.vocabulary import CHILD_SEPARATOR
from tests.persistence.aurora import test_cp_pure_transactions as fixtures
from tests.persistence.aurora import worker_graph_helpers as helpers

cp = fixtures.cp
isolated_cp = fixtures.isolated_cp
owned_graph = helpers.owned_graph


def assignment(eid='root', sid='sid', epoch=1, generation=2):
    return rows.Assignment(AuthorityEpoch(epoch), WorkerExecutionId(eid), SessionId(sid), ExecutionGeneration(generation))


def setup(cp, target=None):
    target = target or assignment()
    digest = rows.secret_digest('adoption-secret')
    result = cp.transaction.run(lambda s: rows.register(s, target, WorkerKind.KANBAN, digest), write=True)
    assert result.status == WorkerStatus.REGISTERED
    return target, digest


def test_registration_adoption_verify_and_stable_replay(cp):
    target, digest = setup(cp)
    result = cp.transaction.run(lambda s: rows.register(s, target, WorkerKind.KANBAN, digest), write=True)
    assert result.last_sequence == 0
    assert len(cp.snapshot['workers']['executions']) == 1
    adopted = cp.transaction.run(lambda s: rows.adopt(s, target, digest), write=True)
    assert adopted.status == WorkerStatus.RUNNING
    verified = cp.transaction.run(lambda s: rows.verify(s, target, digest), write=False)
    assert verified == adopted
    assert cp.snapshot['authority']['epochs'] == [{'singleton': 1, 'epoch': 1, 'instance_id': 'aurora-local'}]


@pytest.mark.parametrize('changes,reason', [
    ({'session_id': 'foreign'}, 'admission_conflict'),
    ({'generation': 3}, 'admission_conflict'),
    ({'epoch': 2}, 'admission_conflict'),
    ({'execution_id': 'other'}, 'stale_generation'),
])
def test_registration_refusal_rolls_back_epoch_and_entire_cut(cp, changes, reason):
    target, digest = setup(cp)
    before = copy.deepcopy(cp.snapshot)
    conflicting = replace(target, **changes)
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.register(s, conflicting, WorkerKind.KANBAN, digest), write=True)
    assert error.value.reason == reason
    assert cp.snapshot == before


@pytest.mark.parametrize('changes,reason', [
    ({'execution_id': 'absent'}, 'not_found'),
    ({'session_id': 'foreign'}, 'permission_denied'),
    ({'generation': True}, 'stale_generation'),
    ({'generation': 3}, 'stale_generation'),
])
def test_assignment_refusals_are_ordered_and_write_free(cp, changes, reason):
    target, digest = setup(cp)
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.adopt(s, replace(target, **changes), digest), write=True)
    assert error.value.reason == reason
    assert cp.snapshot == before


def test_wrong_adoption_secret_and_admission_epoch_refuse(cp):
    target, digest = setup(cp, assignment(eid='admission-worker:authority'))
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.adopt(s, target, rows.secret_digest('other')), write=True)
    assert error.value.reason == 'permission_denied'
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.adopt(s, replace(target, epoch=2), digest), write=True)
    assert error.value.reason == 'stale_epoch'
    assert cp.snapshot == before


@pytest.mark.parametrize('value', [0, -1, True, 1.0, '1'])
def test_epoch_fence_refuses_invalid_values_without_handler(cp, value):
    target, _ = setup(cp)
    before = copy.deepcopy(cp.snapshot)
    receipt = rows.Receipt.prepare(replace(target, epoch=value), 1, 'write', {})
    with pytest.raises(FenceStale):
        cp.transaction.run(lambda s: rows.apply_receipt(s, receipt, lambda *a: pytest.fail('handler reached')), write=True)
    assert cp.snapshot == before


def test_receipt_effect_raw_text_sequence_status_and_replay_share_one_cas(cp):
    target, _ = setup(cp)
    request = rows.Receipt.prepare(target, 1, 'binding.effect', {'literal': '{not json 🌊'})
    calls = []

    def handler(state, sid, payload):
        calls.append((sid, payload))
        state.metadata['entries'].append({'key': 'legacy', 'value': '"already decoded once"'})
        state.authority['receipts'].append({'key': 'raw', 'value': 'literal text, not JSON'})
        return {'nullable': None, 'result': payload['literal']}

    first = cp.transaction.run(lambda s: rows.apply_receipt(s, request, handler), write=True)
    replay = cp.transaction.run(lambda s: rows.apply_receipt(s, request, handler), write=True)
    assert first == replay == {'nullable': None, 'result': '{not json 🌊'}
    assert calls == [('sid', {'literal': '{not json 🌊'})]
    execution = cp.snapshot['workers']['executions'][0]
    assert execution['last_sequence'] == 1 and execution['status'] == 'running'
    receipt = cp.snapshot['workers']['receipts'][0]
    assert receipt['payload_digest'] == request.digest
    assert receipt['result_json'] == json.dumps(first, ensure_ascii=True, allow_nan=False)
    assert cp.snapshot['authority']['receipts'] == [{'key': 'raw', 'value': 'literal text, not JSON'}]
    assert cp.snapshot['revisions'] == dict.fromkeys(helpers.DOMAINS, 3)


def test_receipt_conflicting_replay_and_out_of_order_refuse(cp):
    target, _ = setup(cp)
    request = rows.Receipt.prepare(target, 1, 'write', {})
    cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: {'ok': True}), write=True)
    before = copy.deepcopy(cp.snapshot)
    for request, reason in [(rows.Receipt.prepare(target, 1, 'write', {'different': True}), 'admission_conflict'),
                            (rows.Receipt.prepare(target, 3, 'write', {}), 'invalid_params')]:
        with pytest.raises(AuthorityRefusal) as error:
            cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: pytest.fail('handler reached')), write=True)
        assert error.value.reason == reason
        assert cp.snapshot == before


@pytest.mark.parametrize('cancel', [RuntimeError, KeyboardInterrupt, SystemExit])
def test_effect_failure_rolls_back_receipt_sequence_epoch_and_effects(cp, cancel):
    target, _ = setup(cp)
    before = copy.deepcopy(cp.snapshot)
    request = rows.Receipt.prepare(target, 1, 'handler', {})

    def handler(state, sid, payload):
        state.authority['receipts'].append({'key': 'k', 'value': 'v'})
        state.metadata['entries'].append({'key': 'm', 'value': 'v'})
        state.workers['executions'][0]['last_sequence'] = 900
        raise cancel('effect failed')

    with pytest.raises(cancel):
        cp.transaction.run(lambda s: rows.apply_receipt(s, request, handler), write=True)
    assert cp.snapshot == before


def test_finish_retires_only_live_descendants_and_compacts_only_read_receipts(cp):
    target, _ = setup(cp)
    child = 'root' + CHILD_SEPARATOR + 'c'
    grandchild = child + CHILD_SEPARATOR + 'g'
    sibling = 'root/childish:c'
    cp.snapshot['workers']['executions'].extend([
        helpers.execution(child), helpers.execution(grandchild), helpers.execution(sibling),
        helpers.execution('root' + CHILD_SEPARATOR + 'ended', status='terminal'),
    ])
    cp.snapshot['workers']['receipts'] = [
        {'execution_id': eid, 'sequence': 1, 'payload_digest': 'p', 'result_json': payload}
        for eid, payload in [(child, '{"messages":null}'), (grandchild, '{"session":{}}'),
                             (sibling, '{"messages":[]}'), ('root', '{"value":true}')]]
    cp.snapshot['workers']['executions'][0]['last_sequence'] = 1
    request = rows.Receipt.prepare(target, 2, 'execution.finish', {})
    cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: {'status': 'terminal'}), write=True)
    status = {row['execution_id']: row['status'] for row in cp.snapshot['workers']['executions']}
    assert status == {'root': 'terminal', child: 'terminal', grandchild: 'terminal', sibling: 'registered',
                      'root' + CHILD_SEPARATOR + 'ended': 'terminal'}
    receipts = {r['execution_id']: r['result_json'] for r in cp.snapshot['workers']['receipts'] if r['sequence'] == 1}
    assert receipts == {child: '{"retired": true}', grandchild: '{"retired": true}',
                        sibling: '{"messages":[]}', 'root': '{"value":true}'}


def test_terminal_mutation_ack_replays_but_new_write_refuses(cp):
    target, _ = setup(cp)
    finish = rows.Receipt.prepare(target, 1, 'execution.finish', {})
    assert cp.transaction.run(lambda s: rows.apply_receipt(s, finish, lambda *a: {'status': 'terminal'}), write=True)
    assert cp.transaction.run(lambda s: rows.apply_receipt(s, finish, lambda *a: pytest.fail('replay effect')), write=True)
    request = rows.Receipt.prepare(target, 2, 'write', {})
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: pytest.fail('terminal effect')), write=True)
    assert error.value.reason == 'stale_generation'


def test_compacted_replay_refuses_even_when_payload_digest_matches(cp):
    target, _ = setup(cp)
    request = rows.Receipt.prepare(target, 1, 'read', {})
    cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: {'messages': []}), write=True)
    finish = rows.Receipt.prepare(target, 2, 'execution.finish', {})
    cp.transaction.run(lambda s: rows.apply_receipt(s, finish, lambda *a: {'status': 'terminal'}), write=True)
    with pytest.raises(AuthorityRefusal) as error:
        cp.transaction.run(lambda s: rows.apply_receipt(s, request, lambda *a: pytest.fail('compacted replay')), write=True)
    assert error.value.reason == 'stale_generation'


@pytest.mark.parametrize('sequence', [0, -1, True, 1.0, '1'])
def test_receipt_input_bounds(sequence):
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        rows.Receipt.prepare(assignment(), sequence, 'write', {})


def test_reducer_has_no_alias_to_wire_input():
    wire = helpers.empty()
    state = GraphSnapshot.decode({d: wire[d] for d in helpers.DOMAINS})
    state.authority['receipts'].append({'key': 'changed', 'value': 'raw'})
    assert wire['authority']['receipts'] == []
