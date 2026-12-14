"""Metadata needs only row authorization and the atomic Aurora commit, not preflight reads."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway.session_authority import LiveSession
from gateway.session_contract import SessionRef
from gateway.session_mutations import mutate_session
from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.core.errors import AuthorityRefusal
from tests.gateway.test_aurora_cold_session_mutations import _make_actor, _make_authority, _make_row


@pytest.mark.asyncio
@pytest.mark.parametrize('mounted', [False, True, 'unrelated'])
@pytest.mark.parametrize(('operation', 'payload'), [
    ('rename', {'title': 'New title'}), ('archive', {'archived': True}),
    ('sidebar', {'pinned': True, 'archived': True}),
])
async def test_metadata_transport_budget_and_replay(tmp_path, operation, payload, mounted):
    sid = 'metadata-session'
    authority, store, _ = _make_authority(tmp_path, _make_row(sid))
    calls = []
    receipt = None

    def request(method, path, **kwargs):
        nonlocal receipt
        calls.append((method, path))
        if method == 'GET' and path == f'/v1/sessions/{sid}':
            return {'session': {'id': sid, 'source': 'desktop', 'profile_name': 'default',
                                'started_at': 1, 'runtime_revision': 1, 'runtime_generation': 0}}
        assert (method, path) == ('POST', f'/v1/sessions/{sid}/mutate')
        body = kwargs['body']
        assert body['epoch'] == 7
        assert body['expected_revision'] == 1
        assert body['expected_generation'] == 0
        assert body['principal_id'] == 'uid:1000'
        replayed = receipt is not None
        receipt = receipt or {'session_id': sid, 'operation': operation, 'revision': 2,
                              'execution_generation': 0, **payload}
        return {**receipt, 'replayed': replayed}

    ctx = Context(AuroraTransport(client=SimpleNamespace(request=request)), store.scope, False)
    store.runtime = AuroraRuntime(ctx)
    store.sessions = AuroraSessions(ctx)
    store.bindings.lineage_owner.side_effect = AssertionError('redundant owner lookup')
    store.runtime.has_mutation_receipt = Mock(side_effect=AssertionError('redundant receipt lookup'))
    store.runtime.prepare_mutation = Mock(side_effect=AssertionError('metadata has no prepare phase'))
    live = LiveSession(SimpleNamespace(), 'route')
    live.event_stream.publish = Mock()
    if mounted == 'unrelated':
        authority.sessions['other-session'] = LiveSession(None, 'other-route')
    if mounted is True:
        authority.sessions[sid] = live
        authority.authorize = Mock()
    params = {'session_id': sid, 'request_id': 'request', 'operation': operation, 'payload': payload,
              'expected_revision': 1, 'expected_generation': 0}
    first = await mutate_session(authority, _make_actor(), SessionRef('default', sid), params)
    assert first['revision'] == 2
    assert calls == ([('GET', f'/v1/sessions/{sid}')] if mounted is not True else []) + [
        ('POST', f'/v1/sessions/{sid}/mutate')]
    calls.clear()
    second = await mutate_session(authority, _make_actor(), SessionRef('default', sid), params)
    assert second == {**first, 'replayed': True}
    assert len(calls) <= 2
    assert calls[-1] == ('POST', f'/v1/sessions/{sid}/mutate')
    assert live.event_stream.publish.call_count == int(mounted is True)
    if mounted is True:
        assert live.event_stream.publish.call_args.kwargs == {'event_type': 'session.updated'}


@pytest.mark.asyncio
async def test_metadata_segment_uses_mounted_lineage_gate(tmp_path):
    import asyncio
    import json
    from gateway.session_mutations import _owner_ref

    sid = 'segment'
    authority, store, mutated = _make_authority(tmp_path, _make_row(sid))
    live = LiveSession(None, 'owner-route')
    live.relational_receipt = json.dumps({
        'profile_id': 'default', 'principal_id': 'uid:1000', 'request_id': 'create',
        'session_id': 'owner', 'route': 'owner-route', 'entry': {'session_id': sid},
        'policy': {}, 'lineage': ['owner', sid],
    })
    authority.sessions['owner'] = live
    authority.authorize = Mock()
    store.bindings.lineage_owner.side_effect = AssertionError('remote lineage read')
    params = {'session_id': sid, 'request_id': 'pin', 'operation': 'sidebar',
              'payload': {'pinned': True}, 'expected_revision': 1}
    ref = SessionRef('default', sid)
    assert _owner_ref(authority, ref, params) == SessionRef('default', 'owner')
    async with live.mutation_lock:
        started = asyncio.Event()

        async def mutate():
            started.set()
            return await mutate_session(authority, _make_actor(), ref, params)

        task = asyncio.create_task(mutate())
        await asyncio.wait_for(started.wait(), 2)
        assert not task.done() and not mutated
    result = await asyncio.wait_for(task, 2)
    assert result['session_id'] == sid
    assert authority.authorize.call_args.args[1] == SessionRef('default', 'owner')


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['revision_conflict', 'stale_generation', 'not_found',
                                   'permission_denied', 'admission_conflict', 'stale_epoch'])
async def test_metadata_preserves_atomic_refusals(tmp_path, reason):
    sid = 'metadata-refusal'
    authority, store, _ = _make_authority(tmp_path, _make_row(sid))
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        assert (method, path) == ('POST', f'/v1/sessions/{sid}/mutate')
        raise ControlPlaneError('refused', status=409, detail={'detail': {'reason': reason}})

    store.runtime = AuroraRuntime(Context(AuroraTransport(client=SimpleNamespace(request=request)), store.scope, False))
    params = {'session_id': sid, 'request_id': 'refused', 'operation': 'sidebar',
              'payload': {'pinned': True}, 'expected_revision': 1, 'expected_generation': 0}
    with pytest.raises(AuthorityRefusal) as exc:
        await mutate_session(authority, _make_actor(), SessionRef('default', sid), params)
    assert exc.value.reason == reason
    assert calls == [('POST', f'/v1/sessions/{sid}/mutate')]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['profile', 'capability', 'owner'])
async def test_metadata_gateway_auth_still_precedes_commit(tmp_path, failure):
    sid = 'unauthorized'
    row = _make_row(sid, user_id='uid:999999' if failure == 'owner' else None)
    authority, _store, mutated = _make_authority(tmp_path, row)
    actor = _make_actor(profile_id='other') if failure == 'profile' else _make_actor(
        capabilities=frozenset() if failure == 'capability' else frozenset({'session:control', 'session:read'}))
    params = {'session_id': sid, 'request_id': 'denied', 'operation': 'archive',
              'payload': {'archived': True}, 'expected_revision': 1}
    with pytest.raises(AuthorityRefusal) as exc:
        await mutate_session(authority, actor, SessionRef('default', sid), params)
    assert exc.value.reason == ('profile_mismatch' if failure == 'profile' else 'permission_denied')
    assert mutated == []
