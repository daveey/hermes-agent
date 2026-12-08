"""Normal gateway local preparation consumes only explicit retained closure cuts."""
import copy
from dataclasses import dataclass
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import session_local_recovery as recovery
from gateway import session_retained_origin
from gateway.session import build_session_key
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_origin_reconciliation as publication

retained = publication.retained
owner = publication.owner


@pytest.fixture
def gateway(retained, owner):
    publication.publish(retained, owner)
    transaction = GraphTransaction(CoordinationClient(owner.ctx.transport, retained.owner), read_only=False,
                                   preserve_epoch=True)
    bindings = CPBindings(transaction, owner.ctx)
    store = SimpleNamespace(bindings=bindings)
    store.serves_same_store = lambda other: other is store
    sessions = SimpleNamespace(_entries={}, _lock=threading.RLock(),
        _generate_session_key=build_session_key,
        _persistence_for_key=lambda route: store, _routing_persistence=store,
        _ensure_loaded_locked=lambda: None)
    # Static key generation reads no instance state.
    authority = SimpleNamespace(persistence=store, epoch=7, profile_id=str(retained.local.home),
        runner=SimpleNamespace(session_store=sessions, adapters={}), sessions={}, retired_local=set())
    yield authority, store
    transaction.close()


def test_normal_prepare_publish_and_restorable_use_no_exact_originals(gateway, retained):
    authority, store = gateway
    store.sessions = SimpleNamespace(get=Mock(side_effect=AssertionError('exact session read')))
    store.bindings.compression_adoptable = Mock(side_effect=AssertionError('original adoption'))
    store.bindings.validate_lineage = Mock(side_effect=AssertionError('original lineage'))
    prepared = recovery.prepare_local_session(authority, retained.sid)
    assert prepared[0]['_retained_origin'] is True
    assert prepared[4].model == 'm'
    ref = recovery.publish_local_session(authority, retained.sid, prepared)
    assert ref.session_id == retained.sid
    assert authority.sessions[retained.sid].source.chat_id == retained.sid
    assert authority.runner.adapters[prepared[1].platform].policies[retained.sid] == prepared[4]
    assert recovery.restorable_receipt(authority, retained.sid)[1].session_id == retained.sid
    assert recovery.restore_local_session(authority, retained.sid) == ref
    store.sessions.get.assert_not_called()
    store.bindings.compression_adoptable.assert_not_called()
    store.bindings.validate_lineage.assert_not_called()


@pytest.mark.parametrize('handle', ['key','routing'])
def test_split_assembly_cannot_publish(gateway, retained, handle):
    authority, _store = gateway
    sessions = authority.runner.session_store
    if handle == 'key': sessions._persistence_for_key = lambda route: object()
    else: sessions._routing_persistence = object()
    with pytest.raises(AuthorityRefusal, match='owner_mismatch'):
        recovery.restore_local_session(authority, retained.sid)
    assert authority.sessions == {} and sessions._entries == {}


def test_unmarked_session_keeps_original_preparation(gateway, retained, owner):
    authority, store = gateway
    owner.state['authority']['receipts'] = []
    exact = AuthorityRefusal('storage_unavailable', field='exact_original')
    store.bindings.receipt = Mock(side_effect=exact)
    with pytest.raises(PersistenceError): recovery.prepare_local_session(authority, retained.sid)
    store.bindings.receipt.assert_called_once_with(retained.sid)
    assert authority.sessions == {}


def test_marked_broken_closure_never_falls_back(gateway, retained, owner):
    authority, store = gateway
    owner.state['authority']['targets'] = []
    store.bindings.receipt = Mock(side_effect=AssertionError('original fallback'))
    before = copy.deepcopy(owner.state)
    with pytest.raises(PersistenceError): recovery.prepare_local_session(authority, retained.sid)
    store.bindings.receipt.assert_not_called()
    assert owner.state == before and authority.sessions == {}


def test_storage_refusal_never_enters_exact_fallback(gateway, retained, monkeypatch):
    authority, store = gateway
    store.bindings.receipt = Mock(side_effect=AssertionError('original fallback'))
    monkeypatch.setattr(store.bindings, 'retained_origin', Mock(side_effect=AuthorityRefusal('storage_unavailable')))
    with pytest.raises(PersistenceError): session_retained_origin.restore_if_selected(authority, retained.sid)
    store.bindings.retained_origin.assert_called_once_with(retained.sid, epoch=7)
    store.bindings.receipt.assert_not_called()

@pytest.mark.parametrize('damage', ['turn','completion','wakes','resumes','reasoning','workspace','guard'])
def test_only_unconditionally_noted_heads_qualify(gateway, retained, damage):
    import json
    authority, _ = gateway
    recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    row = dict(payload=dict(text='note',local_automation_v1=dict(identity=json.dumps(['cron','r']))))
    descriptor = row['payload']['local_automation_v1']
    if damage == 'turn': row['payload'] = {'text':'human input'}
    if damage == 'completion': descriptor['identity'] = json.dumps(['completion','r'])
    if damage == 'wakes': descriptor['wakes_parent'] = True
    if damage == 'resumes': descriptor['resumes_parent'] = True
    if damage == 'reasoning': live.pending_reasoning = ('u','high')
    if damage == 'workspace': live.pending_workspace = '/new'
    if damage == 'guard': live.retained_origin_guard = None
    with pytest.raises(AuthorityRefusal, match='permission_denied'):
        session_retained_origin.require_note_head(live, row)


def test_always_note_remains_note_with_viewers(gateway, retained):
    import json
    authority, _ = gateway
    recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    live.subscribers['viewer'] = object()
    row = dict(payload=dict(text='note',local_automation_v1=dict(identity=json.dumps(['cron','r']))))
    assert session_retained_origin.require_note_head(live, row) is True
    assert live.retained_origin_guard['runtime_generation'] == 0
    assert set(live.retained_origin_guard['revisions']) == {'metadata','authority','ledger','workers'}


@pytest.mark.asyncio
async def test_local_retained_note_reaches_common_claim_with_guard(gateway, retained, monkeypatch):
    """The LOCAL preflight falls through to the common guarded claim, not an early claim/return."""
    import json
    from unittest.mock import AsyncMock
    from gateway.session_authority import SessionAuthority
    from gateway import session_automation, session_local_mcp

    authority, store = gateway
    ref = recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]

    @dataclass
    class Queued:
        admission_id: str = 'retained-head'
        request_id: str = 'cron:retained'
        status: str = 'queued'
        payload: object = None

    head = Queued(payload=dict(text='note', local_automation_v1=dict(
        identity=json.dumps(['cron', 'r']), owner=retained.sid, target=retained.sid, route=live.route)))
    claim = Mock(return_value=None)
    store.admissions = SimpleNamespace(list=Mock(return_value=[head]), claim=claim)
    authority._classic_turn_holds = AsyncMock(return_value=False)
    authority._require_admission_open = Mock()
    authority.gate_refusal = Mock(return_value=None)
    authority._stamp_claim = Mock(return_value=None)
    checked = Mock()
    monkeypatch.setattr(session_automation, 'check_local_automation', checked)
    forbidden = AsyncMock(side_effect=AssertionError('retained note must not refreeze MCP'))
    monkeypatch.setattr(session_local_mcp, 'refreeze_editor_mcp', forbidden)

    row, first = await SessionAuthority._claim_next(authority, ref, live)
    assert row is None and first['admission_id'] == head.admission_id
    checked.assert_called_once_with(authority, ref, first)
    claim.assert_called_once_with(epoch=authority.epoch, session_id=retained.sid,
        gate=None, head=head.admission_id, retained_origin_guard=live.retained_origin_guard)
    assert live.retained_origin_guard is not None
    forbidden.assert_not_called()
    authority._stamp_claim.assert_called_once_with(ref, live, None)
