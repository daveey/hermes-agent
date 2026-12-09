"""Warm retained reads are not cold mounts or a grant to claim a successor."""
import copy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from gateway import session_local_recovery as recovery
from persistence.aurora.coordination_cp import origin_restore
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_origin_gateway_restore as gateway_helpers
from tests.persistence.aurora import test_origin_restore as cold_helpers

retained = gateway_helpers.retained
owner = gateway_helpers.owner
gateway = gateway_helpers.gateway
prepared = cold_helpers.prepared


@pytest.mark.parametrize('status', ['started', 'unknown'])
def test_warm_target_reads_busy_session_without_cold_prepare_or_guard_publication(
        gateway, retained, owner, monkeypatch, status):
    authority, store = gateway
    ref = recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    guard = copy.deepcopy(live.retained_origin_guard)
    actual = owner.ctx.transport.request.side_effect

    def busy(method, path, **kwargs):
        result = actual(method, path, **kwargs)
        if path.endswith('/typed-legacy-origin/read'):
            result['admissions'] = [dict(admission_id='running', status=status, generation=1)]
        return result

    monkeypatch.setattr(owner.ctx.transport.request, 'side_effect', busy)
    store.bindings.receipt = Mock(side_effect=AssertionError('exact-original fallback'))
    store.bindings.retained_origin = Mock(side_effect=AssertionError('warm read reran cold preparation'))
    before = copy.deepcopy(owner.state)
    calls = owner.ctx.transport.request.call_count
    assert recovery.transcript_target(authority, ref) == retained.sid
    assert live.retained_origin_guard == guard
    assert owner.ctx.transport.request.call_count == calls + 1
    assert owner.state == before
    store.bindings.retained_origin.assert_not_called()
    store.bindings.receipt.assert_not_called()


@pytest.mark.parametrize('status', ['started', 'unknown'])
def test_warm_producer_validates_view_but_does_not_cold_mount(gateway, retained, owner, monkeypatch, status):
    from gateway import session_automation
    from gateway.platforms.event import MessageEvent
    authority, store = gateway
    ref = recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    adapter = recovery.local_adapter(authority)
    authority.runner._adapter_for_source = lambda source: adapter
    actual = owner.ctx.transport.request.side_effect

    def busy(method, path, **kwargs):
        result = actual(method, path, **kwargs)
        if path.endswith('/typed-legacy-origin/read'):
            result['admissions'] = [dict(admission_id='running', status=status, generation=1)]
        return result

    monkeypatch.setattr(owner.ctx.transport.request, 'side_effect', busy)
    store.bindings.retained_origin = Mock(side_effect=AssertionError('warm delivery used cold preparation'))
    event = MessageEvent(text='next note', source=live.source, internal=True)
    entry = authority.runner.session_store._entries[live.route]
    before = copy.deepcopy(owner.state)
    assert session_automation._local_automation_owner(authority, adapter, event, entry) == (ref, live)
    assert owner.state == before
    store.bindings.retained_origin.assert_not_called()


@pytest.mark.parametrize('damage', ['principal', 'policy', 'route', 'key_store', 'routing_store'])
def test_warm_target_revalidates_live_binding_and_store_identity(gateway, retained, damage):
    authority, _ = gateway
    ref = recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    sessions = authority.runner.session_store
    guard = copy.deepcopy(live.retained_origin_guard)
    if damage == 'principal': live.source.user_id = 'foreign'
    if damage == 'route': live.route = 'foreign'
    if damage == 'policy': recovery.local_adapter(authority).policies[retained.sid] = object()
    if damage == 'key_store': sessions._persistence_for_key = lambda route: object()
    if damage == 'routing_store': sessions._routing_persistence = object()
    with pytest.raises(PersistenceError):
        recovery.transcript_target(authority, ref)
    assert live.retained_origin_guard == guard


@pytest.mark.parametrize('status', ['started', 'unknown'])
def test_warm_view_has_no_claim_guard_and_cold_preparation_still_refuses(retained, prepared, status):
    cut = prepared
    cut.facts['admissions'] = [dict(admission_id='a', status=status, generation=1)]
    before = copy.deepcopy(cut)
    view = origin_restore.validate_view(cut, retained.owner, retained.sid, epoch=7)
    assert view.binding.session_id == retained.sid
    assert view.policy.model == 'm'
    assert not hasattr(view, 'observation')
    with pytest.raises(PersistenceError):
        origin_restore.validate(cut, retained.owner, retained.sid, epoch=7)
    assert cut == before


@pytest.mark.parametrize('damage', ['epoch', 'digest', 'owner', 'target', 'identity', 'child', 'parent', 'reset'])
def test_warm_view_does_not_waive_identity_or_closure_custody(retained, prepared, damage):
    cut = prepared
    rows = cut.graph.authority
    if damage in ('digest', 'owner'):
        marker = next(row for row in rows['receipts'] if row['key'].startswith(cold_helpers.reconcile.PREFIX))
        cold_helpers._change_marker(rows, marker, damage)
    if damage == 'epoch': rows['epochs'][0]['epoch'] = 8
    if damage == 'target': rows['targets'] = []
    if damage == 'identity':
        cut = replace(cut, runtime=replace(cut.runtime, record=replace(cut.runtime.record, user_id='foreign')))
    if damage == 'child': cut.facts['children'] = ['child']
    cut = cold_helpers._changed_runtime(cut, damage)
    before = copy.deepcopy(cut)
    with pytest.raises(PersistenceError):
        origin_restore.validate_view(cut, retained.owner, retained.sid, epoch=7)
    assert cut == before


def test_warm_read_refusal_cannot_use_cached_target_or_change_guard(gateway, retained, monkeypatch):
    authority, store = gateway
    ref = recovery.restore_local_session(authority, retained.sid)
    live = authority.sessions[retained.sid]
    guard = copy.deepcopy(live.retained_origin_guard)
    refusal = Mock(side_effect=PersistenceError('read refused'))
    monkeypatch.setattr(store.bindings, 'retained_origin_view', refusal, raising=False)
    with pytest.raises(PersistenceError):
        recovery.transcript_target(authority, ref)
    refusal.assert_called_once_with(retained.sid, epoch=authority.epoch)
    assert live.retained_origin_guard == guard
