"""Typed adoption preserves exact configuration and does not replay unknown writes."""
import json
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from persistence.authority.bindings import local_session_id
from persistence.aurora.coordination_cp.relational_adoption import AdoptionCut, adopt
from persistence.aurora.coordination_cp.relational_bindings import RelationalBindings
from persistence.aurora.coordination_cp.relational_receipts import RelationalReceipts, PREFIX
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable

OWNER = Owner('a' * 32, '/fixture/home')
ROOT = local_session_id(OWNER.profile_home, 'owner', 'request')


def observation():
    receipt = dict(profile_id=OWNER.profile_home, principal_id='owner', request_id='request',
        session_id=ROOT, route='local-route', policy={'literal': 'unchanged'},
        entry={'session_id': ROOT, 'session_key': 'local-route', 'literal': [1, '2']})
    rows = [dict(id=sid, parent_session_id=parent, source='cli',
        coordination_install_id=OWNER.install_id, coordination_profile_home=OWNER.profile_home,
        runtime_revision=3, started_at='2026-01-01T00:00:00+00:00',
        ended_at='2026-01-01T00:01:00+00:00' if parent is None else None,
        metadata=dict(session_key='local-route', chat_id=ROOT, user_id='owner',
                      end_reason='compression' if parent is None else None))
        for sid, parent in [(ROOT, None), ('child', ROOT)]]
    return {'source': {'receipt': json.dumps(receipt, indent=2), 'adopted_lineage': None, 'sessions': rows}, 'cut': 'a' * 64}


def setup(value=None):
    value = observation() if value is None else value
    cut = AdoptionCut.decode(value, OWNER, ROOT)
    transport = Mock()
    transport.request.side_effect = [value, {'receipt': cut.proposed, 'target_session_id': 'child', 'runtime_revision': 4}]
    transaction = SimpleNamespace(_lock=threading.RLock(), ensure_open=Mock(), client=SimpleNamespace(owner=OWNER))
    ctx = SimpleNamespace(transport=transport, coordination_owner=OWNER)
    return value, cut, transport, transaction, RelationalBindings(transaction, ctx)


def test_compression_prepass_without_receipt_refuses_before_adoption_read():
    _, _, transport, _, bindings = setup()
    transport.request.side_effect = [None]
    with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
        bindings.relational_compression_due(ROOT, epoch=7)
    assert transport.request.call_count == 1
    assert transport.request.call_args.args == ('GET', PREFIX + '/' + ROOT)


def test_compression_prepass_with_receipt_still_qualifies_atomic_cut():
    value, cut, transport, _, bindings = setup()
    transport.request.side_effect = [{'receipt': cut.raw}, value]
    assert bindings.relational_compression_due(ROOT, epoch=7) == cut.binding
    assert [call.args for call in transport.request.call_args_list] == [
        ('GET', PREFIX + '/' + ROOT), ('POST', PREFIX + '/' + ROOT + '/adoption/read')]


def test_selected_binding_uses_one_atomic_typed_command_and_exact_saved_bytes():
    value, cut, transport, transaction, bindings = setup()
    bindings.adopt_untracked_compression(epoch=7, session_id=ROOT, expected=cut.binding)
    assert transport.request.call_count == 2
    read, write = transport.request.call_args_list
    assert read.args == ('POST', PREFIX + '/' + ROOT + '/adoption/read')
    assert write.args == ('POST', PREFIX + '/' + ROOT + '/adoption')
    assert write.kwargs['body'] == {**OWNER.wire(), 'epoch': 7,
        'expected_receipt': value['source']['receipt'], 'expected_cut': value['cut'], 'receipt': cut.proposed}
    saved = json.loads(value['source']['receipt'])
    assert json.loads(cut.proposed) == dict(saved, lineage=[ROOT, 'child'], entry=dict(saved['entry'], session_id='child'))
    assert transaction.ensure_open.call_count >= 2


@pytest.mark.parametrize('source', ['subagent', 'tool'])
def test_worker_child_without_delayed_markers_is_not_a_continuation(source):
    value = observation()
    value['source']['sessions'][-1]['source'] = source
    with pytest.raises(PermanentStoreError):
        AdoptionCut.decode(value, OWNER, ROOT)


@pytest.mark.parametrize('by_id', [False, True])
def test_match_logical_root_keeps_physical_target_and_other_selectors(monkeypatch, by_id):
    from persistence.aurora._admissions import AuroraAdmissions
    from persistence.aurora import _runtime_physical
    _, cut, transport, _, _ = setup()
    ctx = SimpleNamespace(transport=transport, coordination_owner=OWNER, relational_receipts=True)
    monkeypatch.setattr(RelationalReceipts, 'read_raw', lambda self, sid: cut.proposed if sid == ROOT else None)
    row = dict(admission_id='admitted', session_id='child', principal_id='owner', request_id='input',
        status='queued', payload={}, intent='queue', seq=1)
    monkeypatch.setattr(_runtime_physical, 'admissions', lambda ctx, **kw: [row])
    admissions = AuroraAdmissions(ctx)
    selector = {'admission_id': 'admitted'} if by_id else {}
    found = admissions.match(session_id=ROOT, request_id='input', principal_id='owner', **selector)
    assert [r.target_session_id for r in found] == ['child']
    assert admissions.match(session_id=ROOT, request_id='other', **selector) == []


@pytest.mark.parametrize('failure', ['unknown', 'malformed', 'revision'])
def test_unknown_or_malformed_committed_ack_is_not_replayed(failure):
    value, cut, transport, _, bindings = setup()
    ack = {'receipt': cut.proposed, 'target_session_id': 'child', 'runtime_revision': True}
    transport.request.side_effect = [value, StoreUnavailable('unknown') if failure == 'unknown' else
        {} if failure == 'malformed' else ack]
    with pytest.raises((StoreUnavailable, PermanentStoreError)):
        bindings.adopt_untracked_compression(epoch=7, session_id=ROOT, expected=cut.binding)
    assert transport.request.call_count == 2


def test_proven_conflict_reobserves_both_exact_receipt_and_source_cut():
    value, cut, transport, _, bindings = setup()
    conflict = AuthorityRefusal('revision_conflict')
    from hermes_cli.control_plane import ControlPlaneError
    conflict.__cause__ = ControlPlaneError('CAS refused', status=409)
    from persistence.aurora.coordination_cp.transaction import proven_conflict
    # Match the transport's actual structured proof, never infer safety from prose.

    fresh = deepcopy(value)
    fresh['cut'] = 'b' * 64
    fresh['source']['receipt'] = json.dumps(json.loads(cut.raw), separators=(',', ':'))
    transport.request.side_effect = [value, conflict, fresh,
        {'receipt': cut.proposed, 'target_session_id': 'child', 'runtime_revision': 4}]
    if not proven_conflict(conflict):
        pytest.fail('fixture must supply real conflict proof')
    bindings.adopt_untracked_compression(epoch=7, session_id=ROOT, expected=cut.binding)
    assert transport.request.call_args.kwargs['body']['expected_cut'] == 'b' * 64
    assert transport.request.call_args.kwargs['body']['expected_receipt'] == fresh['source']['receipt']


@pytest.mark.parametrize('damage', ['owner', 'identity', 'parent', 'cycle', 'revision'])
def test_malformed_or_foreign_cut_never_authorizes_write(damage):
    value = observation()
    row = value['source']['sessions'][-1]
    if damage == 'owner': row['coordination_install_id'] = 'b' * 32
    if damage == 'identity': row['metadata']['user_id'] = 'foreign'
    if damage == 'parent': row['parent_session_id'] = 'foreign'
    if damage == 'cycle': row['id'] = ROOT
    if damage == 'revision': row['runtime_revision'] = True

    with pytest.raises((PermanentStoreError, AuthorityRefusal)):
        AdoptionCut.decode(value, OWNER, ROOT)


def test_existing_lineage_requires_server_qualification_before_restore():
    value = observation()
    cut = AdoptionCut.decode(value, OWNER, ROOT)
    value['source']['receipt'] = cut.proposed
    pending = AdoptionCut.decode(value, OWNER, ROOT)
    assert pending.due
    with pytest.raises(AuthorityRefusal): pending.current_record()
    value['source']['adopted_lineage'] = [ROOT, 'child']
    qualified = AdoptionCut.decode(value, OWNER, ROOT)
    assert not qualified.due
    assert qualified.current_record().session_id == 'child'


def test_closed_singleton_is_not_compression_work_and_keeps_lifecycle():
    value = observation()
    value['source']['sessions'] = value['source']['sessions'][:1]
    value['source']['sessions'][0]['metadata']['end_reason'] = 'completed'
    cut = AdoptionCut.decode(value, OWNER, ROOT)
    assert not cut.due
    assert cut.current_record().ended_at is not None


def test_adopted_root_enqueues_claims_and_reads_only_the_physical_fifo(monkeypatch):
    from persistence.aurora._admission_physical import admit
    from persistence.aurora._admissions import AuroraAdmissions
    from persistence.aurora import _runtime_physical
    _, cut, transport, _, _ = setup()
    transport.request.side_effect = None
    transport.request.return_value = {}
    ctx = SimpleNamespace(transport=transport, coordination_owner=OWNER, relational_receipts=True,
        read_only=False, require_writable=Mock(), profile='default', runtime_fields=lambda: {'physical_owner': OWNER.wire()})
    monkeypatch.setattr(RelationalReceipts, 'read_raw', lambda self, sid: cut.proposed if sid == ROOT else None)
    monkeypatch.setattr(_runtime_physical, 'admissions', lambda ctx, **kwargs: [])
    admit(ctx, epoch=7, principal_id='owner', session_id=ROOT, request_id='input', payload={},
          intent='queue', gate=None, replaces=None, supersedes=None, hosted=None, fold=None, api_target=None)
    assert transport.request.call_args.args == ('POST', '/v1/sessions/child/admissions')
    assert transport.request.call_args.kwargs['body']['relational_receipt'] == cut.proposed
    admissions = AuroraAdmissions(ctx)
    assert admissions.claim(epoch=7, session_id=ROOT, relational_receipt=cut.proposed) is None
    assert transport.request.call_args.args == ('POST', '/v1/sessions/child/admissions/claim')
    assert transport.request.call_args.kwargs['body']['relational_receipt'] == cut.proposed
    read = Mock(return_value=[])
    monkeypatch.setattr(_runtime_physical, 'admissions', read)
    assert admissions.list(session_id=ROOT) == []
    assert read.call_args.kwargs['session_id'] == 'child'


@pytest.mark.parametrize('physical_owner', [False, True])
def test_child_owner_requires_receipt_membership_not_just_a_stamped_chat(monkeypatch, physical_owner):
    from persistence.aurora.coordination_cp import relational_bindings
    from persistence.aurora._sessions import AuroraSessions
    _, cut, _, _, bindings = setup()
    record = SimpleNamespace(chat_id=ROOT)
    exact_get = Mock(return_value=record)
    monkeypatch.setattr(AuroraSessions, 'get', exact_get)
    monkeypatch.setattr(RelationalReceipts, 'read_raw', lambda self, sid: cut.proposed if sid == ROOT else None)
    if not physical_owner:
        monkeypatch.setattr(bindings, '_effective_session_ctx', lambda: SimpleNamespace(coordination_owner=None))
    monkeypatch.setattr(relational_bindings, 'observe', lambda ctx, sid: SimpleNamespace(record=record))
    assert bindings.lineage_owner('child') == ROOT
    assert bindings.handoff_head('child') == (ROOT, 'child')
    assert bindings.conversation_ids('child') == [ROOT, 'child']
    assert bindings.handoff_head('unrelated-fork') == (None, 'unrelated-fork')
    if not physical_owner:
        assert [call.args for call in exact_get.call_args_list] == [('child',)] * 3 + [('unrelated-fork',)]
    else:
        exact_get.assert_not_called()


@pytest.mark.parametrize('lineage', ['singleton', 'adopted'])
@pytest.mark.parametrize('damage', ['open_completed', 'invalid_end', 'naive_end', 'invalid_start', 'reason_type'])
def test_invalid_typed_lifecycle_cannot_restore_or_authorize_adoption(lineage, damage):
    value = observation()
    if lineage == 'singleton':
        value['source']['sessions'] = value['source']['sessions'][:1]
    else:
        value['source']['receipt'] = AdoptionCut.decode(value, OWNER, ROOT).proposed
        value['source']['adopted_lineage'] = [ROOT, 'child']
    row = value['source']['sessions'][-1]
    row['ended_at'] = None
    row['metadata']['end_reason'] = None
    if damage == 'open_completed':
        row['metadata']['end_reason'] = 'completed'
    if damage in ('invalid_end', 'naive_end'):
        row['ended_at'] = 'invalid' if damage == 'invalid_end' else '2026-01-01T00:01:00'
        row['metadata']['end_reason'] = 'completed'
    if damage == 'invalid_start':
        row['started_at'] = None
    if damage == 'reason_type':
        row['metadata']['end_reason'] = 42
    transport = Mock()
    transport.request.return_value = value
    transaction = SimpleNamespace(_lock=threading.RLock(), ensure_open=Mock())
    adapter = RelationalReceipts(transport, OWNER)
    with pytest.raises(PermanentStoreError):
        adopt(transaction, adapter, epoch=7, session_id=ROOT, expected=None)
    assert transport.request.call_count == 1


def test_qualified_closed_child_preserves_lifecycle_without_adoption():
    value = observation()
    value['source']['receipt'] = AdoptionCut.decode(value, OWNER, ROOT).proposed
    value['source']['adopted_lineage'] = [ROOT, 'child']
    row = value['source']['sessions'][-1]
    row['ended_at'] = '2026-01-01T00:02:00+00:00'
    row['metadata']['end_reason'] = 'completed'
    cut = AdoptionCut.decode(value, OWNER, ROOT)
    assert not cut.due
    record = cut.current_record()
    assert record.session_id == 'child'
    assert record.ended_at is not None
    assert record.end_reason == 'completed'


@pytest.mark.parametrize('retry_payload', [
    {'text': 'original', 'count': 1},
    {'text': 'original', 'count': 1, 'surface_v1': {'client': {'version': 'new'}}},
    {'text': 'changed', 'count': 1},
    {'text': 'original', 'count': True},
    {'text': 'original', 'count': 1.0},
])
def test_completed_request_before_adoption_keeps_original_fifo_on_retry(monkeypatch, retry_payload):
    from persistence.aurora._admission_physical import admit
    from persistence.aurora._admissions import AuroraAdmissions
    from persistence.aurora import _runtime_physical
    _, cut, transport, _, _ = setup()
    transport.reset_mock()
    ctx = SimpleNamespace(transport=transport, coordination_owner=OWNER, relational_receipts=True,
        read_only=False, require_writable=Mock())
    original = dict(admission_id='admitted', session_id=ROOT, principal_id='owner', request_id='input',
        status='terminal', outcome='completed', payload={'text': 'original', 'count': 1}, intent='queue', seq=1)
    monkeypatch.setattr(RelationalReceipts, 'read_raw', lambda self, sid: cut.proposed)
    read = Mock(return_value=[original])
    monkeypatch.setattr(_runtime_physical, 'admissions', read)
    monkeypatch.setattr(_runtime_physical, 'observation', lambda ctx: {'epoch': 7})
    kwargs = dict(epoch=7, principal_id='owner', session_id=ROOT, request_id='input',
        payload=retry_payload, intent='queue', gate=None,
        replaces=None, supersedes=None, hosted=None, fold=None, api_target=None)
    from persistence.authority.vocabulary import admission_fingerprint, retry_input
    changed = admission_fingerprint(canonical_target=ROOT, payload=retry_input(retry_payload)) != admission_fingerprint(
        canonical_target=ROOT, payload=original['payload'])
    if changed:
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            admit(ctx, **kwargs)
    else:
        assert admit(ctx, **kwargs) == {'admission': original, 'replayed': True}
        found = AuroraAdmissions(ctx).find(principal_id='owner', session_id=ROOT, request_id='input')
        assert found.admission_id == 'admitted'
        assert found.target_session_id == ROOT
    transport.request.assert_not_called()
    assert read.call_args.kwargs == {'request_id': 'input', 'principal_id': 'owner'}


def test_decode_accepts_receipt_larger_than_64k_up_to_control_plane_cap():
    value = observation()
    receipt = json.loads(value['source']['receipt'])
    receipt['policy'] = {'literal': 'x' * 108000}
    value['source']['receipt'] = json.dumps(receipt)
    assert 65536 < len(value['source']['receipt'].encode()) <= 262144
    assert AdoptionCut.decode(value, OWNER, ROOT).raw == value['source']['receipt']


def test_decode_refuses_receipt_over_control_plane_cap():
    value = observation()
    receipt = json.loads(value['source']['receipt'])
    receipt['policy'] = {'literal': 'x' * 262144}
    value['source']['receipt'] = json.dumps(receipt)
    with pytest.raises(PermanentStoreError):
        AdoptionCut.decode(value, OWNER, ROOT)


def _legacy_observation(meta):
    value = observation()
    receipt = json.loads(value['source']['receipt'])
    receipt['legacy_session_id'] = ROOT
    receipt['principal_id'] = 'owner'
    value['source']['receipt'] = json.dumps(receipt)
    row = value['source']['sessions'][0]
    row['ended_at'] = None
    row['metadata'] = meta
    del value['source']['sessions'][1:]
    return value


def test_decode_accepts_self_adopted_legacy_row_without_route_stamps():
    # live hermes-hub Desktop rows carry only chat_id: adoption must not call that an invalid observation
    cut = AdoptionCut.decode(_legacy_observation(dict(chat_id=ROOT, created_source='desktop')), OWNER, ROOT)
    assert cut.binding.legacy_session_id == ROOT


def test_decode_still_refuses_legacy_row_stamped_with_a_foreign_identity():
    for meta in (dict(chat_id='other'), dict(chat_id=ROOT, user_id='intruder'), dict(chat_id=ROOT, session_key='x')):
        with pytest.raises(PermanentStoreError):
            AdoptionCut.decode(_legacy_observation(meta), OWNER, ROOT)


def test_decode_still_requires_route_stamps_without_legacy_binding():
    value = observation()
    value['source']['sessions'][0]['metadata'] = dict(chat_id=ROOT, end_reason='compression')
    with pytest.raises(PermanentStoreError):
        AdoptionCut.decode(value, OWNER, ROOT)


def test_decode_accepts_self_adopted_legacy_row_without_coordination_stamps():
    # live hermes-hub rows from before coordination stamping carry neither install nor profile home
    value = _legacy_observation(dict(chat_id=ROOT, created_source='desktop'))
    value['source']['sessions'][0].update(coordination_install_id=None, coordination_profile_home=None)
    assert AdoptionCut.decode(value, OWNER, ROOT).binding.legacy_session_id == ROOT


def test_decode_refuses_foreign_or_half_stamped_legacy_row():
    for stamps in (dict(coordination_install_id='other'), dict(coordination_profile_home='/other'),
                   dict(coordination_install_id=None), dict(coordination_profile_home=None)):
        value = _legacy_observation(dict(chat_id=ROOT, created_source='desktop'))
        value['source']['sessions'][0].update(stamps)
        with pytest.raises(PermanentStoreError):
            AdoptionCut.decode(value, OWNER, ROOT)


def test_decode_requires_coordination_stamps_without_legacy_binding():
    value = observation()
    value['source']['sessions'][0].update(coordination_install_id=None, coordination_profile_home=None)
    with pytest.raises(PermanentStoreError):
        AdoptionCut.decode(value, OWNER, ROOT)
