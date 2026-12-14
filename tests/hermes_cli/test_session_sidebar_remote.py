"""Standalone sidebar PATCH uses the remote runtime, never gateway discovery."""
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from gateway.session_contract import SessionActor
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def remote_sidebar(tmp_path, monkeypatch):
    from hermes_cli import web_server_sessions as sessions
    from hermes_cli.web_routers import sessions as routes
    from hermes_cli import web_server as web

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(web, '_SESSION_TOKEN', 'fixture-token')
    row = SimpleNamespace(source='desktop', user_id='uid:1000', chat_id=None,
                          session_key=None, profile_name='default', runtime_revision=0)
    calls, receipts = [], {}

    def cp_request(method, path, **kwargs):
        assert method == 'POST' and path == '/v1/sessions/sid/mutate'
        body = kwargs['body']
        calls.append(body)
        key = (body['principal_id'], body['request_id'])
        if key in receipts:
            previous, result = receipts[key]
            if previous != body:
                raise AuthorityRefusal('request_id_conflict')
            return {**result, 'replayed': True}
        if body['expected_revision'] != row.runtime_revision:
            raise AuthorityRefusal('revision_conflict')
        if body.get('expected_generation', 0) != 0:
            raise AuthorityRefusal('stale_generation')
        row.runtime_revision += 1
        result = dict(session_id='sid', operation='sidebar', revision=row.runtime_revision)
        receipts[key] = (body, result)
        return result

    runtime = AuroraRuntime(Context(SimpleNamespace(request=cp_request),
                                   ProfileScope(tmp_path, 'default'), False))
    monkeypatch.setattr(runtime, 'current_epoch', lambda: 7)
    store = SimpleNamespace(capabilities=SimpleNamespace(remote=True),
                            scope=ProfileScope(tmp_path, 'default'), runtime=runtime,
                            sessions=SimpleNamespace(get=lambda sid: row if sid == 'sid' else None),
                            close=Mock())
    monkeypatch.setattr('persistence_assembly.store_location', lambda scope: None)
    monkeypatch.setattr(sessions, '_open_session_db_for_profile', lambda *a, **kw: store)
    actor = SessionActor('uid:1000', str(tmp_path), frozenset({'session:read', 'session:control'}), 'http')
    original_context = sessions._session_mutation_context
    monkeypatch.setattr(sessions, '_session_mutation_context', lambda request, profile: (None, actor))
    discovery = Mock(return_value=SimpleNamespace(endpoint=None, state='inaccessible', reason_code='control_timeout'))
    monkeypatch.setattr('hermes_cli.gateway_runtime.discover_gateway_endpoint', discovery)
    connect = Mock(side_effect=AssertionError('must not mint a ticket or open WS'))
    monkeypatch.setattr('hermes_cli.gateway_client.connect_gateway', connect)
    maintenance = Mock(side_effect=AssertionError('no local maintenance lock'))
    monkeypatch.setattr(sessions, '_with_session_maintenance', maintenance)
    retention, invalidate = Mock(), Mock()
    monkeypatch.setattr('session_retention.emit_session_deleted', retention)
    monkeypatch.setattr(routes, '_invalidate_session_caches', invalidate)
    app = FastAPI()
    app.state.auth_required = False
    app.include_router(routes.manage_router)
    return SimpleNamespace(app=app, row=row, calls=calls, discovery=discovery, connect=connect,
                           store=store, retention=retention, invalidate=invalidate,
                           original_context=original_context)


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [{'archived': True}, {'pinned': True}, {'title': 'New title'},
                                    {'hidden': True}, {'unread': True}])
async def test_remote_sidebar_patch_and_receipt_replay(remote_sidebar, payload):
    env = remote_sidebar
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url='http://localhost',
                                 headers={'Authorization': 'Bearer fixture-token'}) as client:
        body = dict(request_id='edit', expected_revision=0, expected_generation=0, **payload)
        first = await client.patch('/api/sessions/sid', json=body)
        assert first.status_code == 200, first.text
        assert first.json()['revision'] == 1
        retry = await client.patch('/api/sessions/sid', json=body)
        assert retry.status_code == 200, retry.text
        assert retry.json()['revision'] == 1
        assert retry.json()['replayed'] is True
        conflict = await client.patch('/api/sessions/sid', json={**body, 'request_id': 'competitor'})
        assert conflict.status_code == 409
        assert conflict.json()['detail'] == 'revision_conflict'
        reused = await client.patch('/api/sessions/sid', json={**body, 'expected_revision': 1})
        assert reused.status_code == 409
        assert reused.json()['detail'] == 'request_id_conflict'
    assert env.row.runtime_revision == 1
    assert env.calls[0] == dict(epoch=7, profile_name='default', principal_id='uid:1000',
                               request_id='edit', expected_revision=0, expected_generation=0,
                               operation='sidebar', payload=payload)
    env.discovery.assert_not_called()
    env.connect.assert_not_called()
    assert env.invalidate.call_count == 2
    assert env.retention.call_count == (1 if payload.get('archived') else 0)
    if payload.get('archived'):
        env.retention.assert_called_once_with(env.store.scope.profile_dir, ('sid',), reason='archive', primary='sid')
    assert env.store.close.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value,status,reason', [
    ('user_id', 'uid:2000', 403, 'permission_denied'),
    ('profile_name', 'other', 403, 'profile_mismatch'),
])
async def test_remote_sidebar_row_authorization(remote_sidebar, field, value, status, reason):
    env = remote_sidebar
    setattr(env.row, field, value)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url='http://localhost',
                                 headers={'Authorization': 'Bearer fixture-token'}) as client:
        response = await client.patch('/api/sessions/sid', json=dict(request_id='edit', expected_revision=0, pinned=True))
    assert response.status_code == status, response.text
    assert response.json()['detail'] == reason
    assert env.calls == []
    env.discovery.assert_not_called()
    env.invalidate.assert_not_called()
    env.retention.assert_not_called()
    env.store.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['reset', 'rewind', 'compress', 'model', 'reasoning', 'workspace',
                                      'branch', 'delete', 'import'])
async def test_non_sidebar_operations_keep_gateway_forward(remote_sidebar, monkeypatch, operation):
    from hermes_cli import web_server_sessions as sessions
    from unittest.mock import AsyncMock
    forward = AsyncMock(return_value={'revision': 1})
    monkeypatch.setattr(sessions, '_mutate_via_gateway_owner', forward)
    result = await sessions._mutate_session_request(None, None, 'sid', request_id='edit',
                expected_revision=0, operation=operation, payload={})
    assert result == {'ok': True, 'revision': 1}
    forward.assert_awaited_once()
    assert remote_sidebar.calls == []
    remote_sidebar.store.close.assert_not_called()


@pytest.mark.asyncio
async def test_remote_sidebar_uses_authenticated_http_context(remote_sidebar, monkeypatch):
    from gateway.owner_identity import host_owner_subject
    from hermes_cli import web_server_sessions as sessions
    env = remote_sidebar
    monkeypatch.setattr(sessions, '_session_mutation_context', env.original_context)
    env.row.user_id = host_owner_subject()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url='http://localhost') as client:
        body = dict(request_id='edit', expected_revision=0, pinned=True)
        denied = await client.patch('/api/sessions/sid', json=body)
        assert denied.status_code == 401
        allowed = await client.patch('/api/sessions/sid', json=body,
                                      headers={'Authorization': 'Bearer fixture-token'})
        assert allowed.status_code == 200, allowed.text
    assert env.calls[0]['principal_id'] == host_owner_subject()
    env.discovery.assert_not_called()


@pytest.mark.asyncio
async def test_remote_sidebar_preserves_generation_and_requires_existing_epoch(remote_sidebar, monkeypatch):
    env = remote_sidebar
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url='http://localhost',
                                 headers={'Authorization': 'Bearer fixture-token'}) as client:
        body = dict(request_id='edit', expected_revision=0, expected_generation=1, pinned=True)
        stale = await client.patch('/api/sessions/sid', json=body)
        assert stale.status_code == 409
        assert stale.json()['detail'] == 'stale_generation'
        monkeypatch.setattr(env.store.runtime, 'current_epoch', lambda: None)
        unavailable = await client.patch('/api/sessions/sid', json=body)
        assert unavailable.status_code == 503
        assert unavailable.json()['detail'] == 'storage_unavailable'
    assert len(env.calls) == 1
    assert env.row.runtime_revision == 0
    env.discovery.assert_not_called()


def test_standalone_native_http_profile_boundary(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from hermes_cli import web_server_sessions as sessions
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    request = SimpleNamespace(state=SimpleNamespace(native_http_principal={
        'subject': 'uid:1000', 'profile_id': str(tmp_path / 'other')}, session=None),
        app=SimpleNamespace(state=SimpleNamespace(session_authority=None, gateway_runner=None)))
    with pytest.raises(HTTPException) as exc:
        sessions._session_mutation_context(request, None)
    assert exc.value.status_code == 403
    assert exc.value.detail == 'profile_mismatch'
