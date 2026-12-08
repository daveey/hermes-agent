"""Cold retained closure qualification is separate from delivery authority."""
import copy
import json
from dataclasses import replace

import pytest

from persistence.aurora.coordination_cp import origin_restore
from persistence.aurora.coordination_cp import origin_reconciliation as reconcile
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_origin_reconciliation as publication
from tests.persistence.aurora import worker_graph_helpers as graph

retained = publication.retained
owner = publication.owner


@pytest.fixture
def prepared(retained, owner):
    cut = publication.publish(retained, owner)
    return cut


def test_explicit_fresh_cold_read_has_one_cut_no_writes(retained, owner, prepared):
    r = retained
    before = copy.deepcopy(owner.state)
    calls = owner.ctx.transport.request.call_count
    result = origin_restore.read(owner.ctx, r.sid, epoch=7)
    assert result.binding.session_id == r.sid
    assert result.binding.route == r.route
    assert result.policy.model == 'm'
    assert result.observation.runtime.exact_originals_available is False
    assert owner.ctx.transport.request.call_count == calls + 1
    assert owner.state == before


@pytest.mark.parametrize('damage', ['marker','digest','source_epoch','owner','policy','target','alias','shadow',
    'retired','child','conversation','parent','compression','unknown','started','native_lease',
    'imported_lease','worker_unknown','compression_lock','handoff','epoch','peer','foreign_receipt','reset','boundary'])
def test_incomplete_ambiguous_or_busy_cut_cannot_prepare(retained, owner, prepared, damage):
    r, cut = retained, prepared
    rows, facts, workers = cut.graph.authority, cut.facts, cut.graph.workers
    marker = next(row for row in rows['receipts'] if row['key'] == reconcile.PREFIX + r.sid)
    _change_marker(rows, marker, damage)
    if damage == 'policy':
        next(row for row in rows['receipts'] if row['key'] == publication.source.POLICY_PREFIX+r.sid)['value'] += ' '
    if damage == 'target': rows['targets'] = []
    if damage == 'alias': rows['routing'].append(dict(rows['routing'][0], session_key='alias',
        entry_json=json.dumps(dict(session_id=r.sid,session_key='alias'))))
    if damage == 'shadow': cut.graph.metadata['entries'].append(dict(key=marker['key'], value=marker['value']))
    if damage == 'retired': rows['receipts'].append(dict(key=publication.source.RETIRED_PREFIX+r.sid, value='{}'))
    if damage == 'child': facts['children'] = ['child']
    if damage == 'conversation': facts['conversation_id'] = 'foreign'
    cut = _changed_runtime(cut, damage)
    if damage in ('unknown','started'): facts['admissions'] = [dict(admission_id='a',status=damage,generation=1)]
    if damage == 'native_lease': facts['native_turn_leases'] = [dict(holder='h', expires_at='2099-01-01T00:00:00+00:00')]
    if damage == 'imported_lease': facts['imported_turn_leases'] = [dict(holder='h', expires_at=4102444800)]
    if damage == 'worker_unknown': workers['executions'] = [graph.execution(sid=r.sid,status='unknown')]
    if damage == 'compression_lock': workers['compression_locks'] = [dict(session_id=r.sid, holder='h',
        acquired_at=1,expires_at=4102444800)]
    if damage == 'handoff': workers['handoffs'] = [dict(session_id=r.sid)]
    if damage == 'epoch': rows['epochs'][0]['epoch'] = 8
    if damage == 'peer': rows['peers'] = [dict(session_id=r.sid)]
    if damage == 'foreign_receipt': rows['receipts'].append(dict(key=publication.source.POLICY_PREFIX+'foreign',
        value=json.dumps(dict(entry=dict(session_id=r.sid)))))
    before = copy.deepcopy(cut)
    with pytest.raises(PersistenceError): origin_restore.validate(cut, r.owner, r.sid, epoch=7)
    assert cut == before


def _change_marker(rows, marker, damage):
    if damage == 'marker':
        rows['receipts'].remove(marker)
    if damage in ('digest','source_epoch','owner'):
        value = json.loads(marker['value'])
        key, replacement = {'digest':('sha256','0'*64), 'source_epoch':('source_epoch',True),
            'owner':('install_id','foreign')}[damage]
        value[key] = replacement
        marker['value'] = json.dumps(value)


def _changed_runtime(cut, damage):
    changes = {'parent': dict(parent_session_id='parent'), 'compression': dict(end_reason='compression'),
        'reset': dict(reset_from='old'), 'boundary': dict(end_reason='session_reset')}
    if damage in changes:
        return replace(cut, runtime=replace(cut.runtime, record=replace(cut.runtime.record, **changes[damage])))
    return cut


def test_expired_leases_and_queued_head_do_not_grant_execution(retained, prepared):
    r, cut = retained, prepared
    cut.facts['admissions'] = [dict(admission_id='new',status='queued',generation=0)]
    cut.facts['native_turn_leases'] = [dict(holder='expired',expires_at='2000-01-01T00:00:00+00:00')]
    cut.facts['imported_turn_leases'] = [dict(holder='expired',expires_at=1)]
    assert origin_restore.validate(cut, r.owner, r.sid, epoch=7).binding.session_id == r.sid
    assert cut.facts['admissions'][0]['status'] == 'queued'


def test_read_refusal_never_retries_or_falls_back(retained, owner, prepared, monkeypatch):
    r = retained
    actual = owner.ctx.transport.request
    def unavailable(*args, **kw):
        raise publication.StoreUnavailable('read unavailable')
    monkeypatch.setattr(owner.ctx.transport, 'request', publication.Mock(side_effect=unavailable))
    with pytest.raises(PersistenceError): origin_restore.read(owner.ctx, r.sid, epoch=7)
    assert owner.ctx.transport.request.call_count == 1
    monkeypatch.setattr(owner.ctx.transport, 'request', actual)


def test_runtime_identity_is_rechecked_from_same_cut(retained, prepared):
    r, cut = retained, prepared
    cut = replace(cut, runtime=replace(cut.runtime, record=replace(cut.runtime.record, user_id='foreign')))
    with pytest.raises(PersistenceError): origin_restore.validate(cut, r.owner, r.sid, epoch=7)


@pytest.mark.parametrize('reason', ['compression','session_reset'])
def test_retained_target_continuation_refuses_even_with_matching_digest(retained, reason):
    r = retained
    r.local.write(lambda conn: conn.execute('UPDATE binding_targets SET end_reason=? WHERE session_id=?', (reason,r.sid)))
    owner = publication.owner.__wrapped__(r)
    cut = publication.publish(r,owner)
    with pytest.raises(PersistenceError): origin_restore.validate(cut,r.owner,r.sid,epoch=7)
