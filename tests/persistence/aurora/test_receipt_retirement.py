"""Permanent scoped deletion evidence, conservative vetoes and real CAS races."""
import copy
import json

import pytest

from persistence.aurora.coordination_cp.receipt_retirement import AUDIT_PREFIX
from persistence.core.errors import AuthorityRefusal, PersistenceError
from persistence.core.canonical import canonical_json
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from tests.persistence.aurora import test_receipt_snapshots as snapshots
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = snapshots.owned_graph
isolated_cp = snapshots.isolated_cp
cp = snapshots.cp


def seed(cp, *, lineage=None):
    spec = snapshots.binding()
    receipt = dict(profile_id='p', principal_id='u', request_id='r', session_id=spec.session_id,
                   route=spec.route, policy=dict(spec.policy), entry=dict(spec.entry))
    if lineage:
        receipt.update(lineage=[spec.session_id, *lineage], entry=dict(spec.entry, session_id=lineage[-1]))
    cp.snapshot['authority']['receipts'] = [dict(key=POLICY_PREFIX + spec.session_id, value=canonical_json(receipt))]
    for sid in receipt.get('lineage', [spec.session_id]):
        cp.snapshot['authority']['receipts'].append(dict(key=RETIRED_PREFIX + sid,
            value=json.dumps(dict(own=True, retired_at=1))))
    return spec, receipt


def retire(cp):
    return cp.bindings.release_handed_off_receipts(epoch=1, lanes=frozenset())


def test_delete_evidence_retires_policy_not_history_or_replay_fences(cp):
    spec, receipt = seed(cp, lineage=['segment'])
    fences = copy.deepcopy(cp.snapshot['authority']['receipts'][1:])
    assert retire(cp) == {}
    rows = cp.snapshot['authority']['receipts']
    assert rows[:2] == fences
    assert rows[-1]['key'] == AUDIT_PREFIX + spec.session_id
    assert len(rows[-1]['value'].encode()) < 2048
    # Audit hydration preserves the exact frozen policy; it is not a live receipt.
    observed = cp.transaction.run(lambda state: state.authority['receipts'][-1], write=False)
    assert json.loads(observed['value']) == receipt
    with pytest.raises(AuthorityRefusal, match='not_found'):
        cp.bindings.reserve(epoch=1, binding=spec, owner=None)
    assert cp.snapshot['ledger'] == {'delegations': [], 'subagents': []}
    assert cp.snapshot['workers'] == {table.label: [] for table in helpers.TABLES if table.domain == 'workers'}
    before = copy.deepcopy(rows)
    retire(cp)
    assert cp.snapshot['authority']['receipts'] == before


@pytest.mark.parametrize('change', ['missing', 'foreign', 'expiring', 'malformed', 'boolean_time', 'nan_time',
                                    'half_lineage', 'wrong_target', 'wrong_owner', 'archived', 'ended',
                                    'lease', 'execution', 'routing', 'subagent', 'audit_collision'])
def test_no_retirement_without_uncontradicted_permanent_evidence(cp, change):
    spec, receipt = seed(cp, lineage=['segment'])
    rows = cp.snapshot['authority']['receipts']
    if change == 'missing': rows[:] = rows[:1]
    if change == 'foreign': rows[1]['value'] = '{"retired_at":1,"own":false}'
    if change == 'expiring': rows[1]['value'] = '{"retired_at":1,"own":true,"expires":false}'
    if change == 'malformed': rows[1]['value'] = 'broken'
    if change == 'boolean_time': rows[1]['value'] = '{"retired_at":true,"own":true}'
    if change == 'nan_time': rows[1]['value'] = '{"retired_at":NaN,"own":true}'
    if change == 'half_lineage': rows.pop()
    if change == 'wrong_target':
        receipt['entry']['session_id'] = 'another'
        rows[0]['value'] = json.dumps(receipt)
    if change == 'wrong_owner':
        receipt['session_id'] = 'another'
        rows[0]['value'] = json.dumps(receipt)
    if change in ('archived', 'ended'):
        cp.snapshot['authority']['targets'] = [dict(session_id='segment', owner_id=spec.session_id,
            source='cli', route=spec.route, title=None, parent_session_id=None,
            started_at=1.0, ended_at=2.0, end_reason='archive' if change == 'archived' else 'idle')]
    if change == 'lease':
        cp.snapshot['workers']['turn_leases'] = [dict(conversation_id='segment', holder='opaque', acquired_at=0., expires_at=0.)]
    if change == 'execution':
        cp.snapshot['workers']['executions'] = [helpers.execution(sid='segment', status='unknown')]
    if change == 'routing':
        cp.snapshot['authority']['routing'] = [dict(scope='', session_key=spec.route,
            entry_json='{"session_id":"segment"}', updated_at=1.)]
    if change == 'subagent':
        cp.snapshot['ledger']['subagents'] = [dict(subagent_id='child', state='paused', pinned=0, stop_cause=None,
            owner_pid=None, owner_started_at=None, record_json='{}', created_at=1., updated_at=1., expires_at=None)]
    if change == 'audit_collision': rows.append(dict(key=AUDIT_PREFIX + spec.session_id, value='different'))
    before = copy.deepcopy(rows)
    retire(cp)
    assert cp.snapshot['authority']['receipts'] == before


def test_conflict_revalidates_deletion_fence_before_retirement(cp):
    spec, _ = seed(cp)
    def competing(state, body):
        if state.replaces == 1:
            state.snapshot['authority']['receipts'] = [state.snapshot['authority']['receipts'][0]]
            state.snapshot['revisions']['authority'] += 1
    cp.before_replace = competing
    retire(cp)
    assert cp.replaces == 2
    assert [row['key'] for row in cp.snapshot['authority']['receipts']] == [POLICY_PREFIX + spec.session_id]


def test_unknown_retirement_ack_does_not_replay(cp):
    spec, _ = seed(cp)
    cp.replace_reply = 0, b''
    with pytest.raises(PersistenceError):
        retire(cp)
    assert cp.replaces == 1
    assert any(row['key'] == AUDIT_PREFIX + spec.session_id for row in cp.snapshot['authority']['receipts'])


def test_stale_epoch_does_not_retire_or_upload(cp):
    spec, _ = seed(cp)
    cp.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=2, instance_id='current')]
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        retire(cp)
    assert cp.replaces == 0 and cp.snapshot_calls == []
    assert cp.snapshot['authority']['receipts'][0]['key'] == POLICY_PREFIX + spec.session_id
