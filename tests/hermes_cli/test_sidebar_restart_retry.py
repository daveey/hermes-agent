"""Sidebar edits retain their fenced identity across brief gateway restarts."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from hermes_cli import web_server_sessions
from hermes_cli.gateway_runtime import GatewayDiscovery


def _request(monkeypatch, tmp_path):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    # Restart retry applies to local single-writer stores; Aurora bypasses discovery.
    monkeypatch.setattr('persistence_assembly.store_location', lambda scope: tmp_path / 'state.db')
    return SimpleNamespace(
        state=SimpleNamespace(native_http_principal=None,
                              session=SimpleNamespace(user_id='user-a', provider='oidc', issuer='https://idp.example')),
        app=SimpleNamespace(state=SimpleNamespace(auth_required=True, session_authority=None, gateway_runner=None)))


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['starting', 'draining', 'inaccessible'])
@pytest.mark.parametrize('payload', [{'archived': True}, {'archived': False}, {'pinned': True},
                                     {'hidden': True}, {'title': 'renamed'}, {'unread': False}])
async def test_sidebar_patch_waits_for_owner_then_sends_one_fenced_mutation(tmp_path, monkeypatch, state, payload):
    from hermes_cli.web_models import SessionRename
    from hermes_cli.web_routers.sessions import rename_session_endpoint

    request = _request(monkeypatch, tmp_path)
    discoveries = []
    calls = []
    sleep = AsyncMock()

    def discover(home, timeout=2.0):
        discoveries.append(home)
        # The reason code need not equal the state (draining publishes update_paused).
        if len(discoveries) <= 2:
            return GatewayDiscovery(state, reason_code={'draining': 'update_paused', 'inaccessible': 'control_timeout'}.get(state))
        return SimpleNamespace(state='ready', endpoint='owner-endpoint')

    @asynccontextmanager
    async def connect(endpoint=None, subject=None):
        assert endpoint == 'owner-endpoint'
        assert subject == 'auth:v1:["oidc","https://idp.example","user-a"]'

        class Client:
            async def rpc(self, method, **params):
                calls.append((method, params))
                return {'session_id': 'session-1', 'operation': 'sidebar', 'revision': 8}

        yield Client()

    def no_offline(*args, **kwargs):
        pytest.fail('A restarting gateway must never open an offline writer')

    monkeypatch.setattr('hermes_cli.gateway_runtime.discover_gateway_endpoint', discover)
    monkeypatch.setattr('hermes_cli.gateway_client.connect_gateway', connect)
    monkeypatch.setattr(web_server_sessions, '_mutate_offline_store', no_offline)
    monkeypatch.setattr(web_server_sessions.asyncio, 'sleep', sleep)
    result = await rename_session_endpoint('session-1', SessionRename(
        request_id='req-1', expected_revision=7, expected_generation=3, **payload), request)

    assert result == {'ok': True, 'session_id': 'session-1', 'operation': 'sidebar', 'revision': 8}
    assert discoveries == [tmp_path.resolve()] * 3
    assert [call.args[0] for call in sleep.await_args_list] == [0.25, 0.5]
    assert calls == [('session.mutate', {'session_id': 'session-1', 'request_id': 'req-1',
        'expected_revision': 7, 'expected_generation': 3, 'operation': 'sidebar', 'payload': payload})]


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['starting', 'draining', 'inaccessible'])
async def test_sidebar_restart_wait_is_bounded_without_offline_fallback(tmp_path, monkeypatch, state):
    request = _request(monkeypatch, tmp_path)
    discoveries = []
    sleep = AsyncMock()

    def discover(home, timeout=2.0):
        discoveries.append(home)
        return GatewayDiscovery(state, reason_code='control_timeout' if state == 'inaccessible' else None)

    def no_offline(*args, **kwargs):
        pytest.fail('Retry exhaustion must not open an offline writer')

    monkeypatch.setattr('hermes_cli.gateway_runtime.discover_gateway_endpoint', discover)
    monkeypatch.setattr(web_server_sessions, '_mutate_offline_store', no_offline)
    monkeypatch.setattr(web_server_sessions.asyncio, 'sleep', sleep)
    with pytest.raises(HTTPException) as exc:
        await web_server_sessions._mutate_session_request(
            request, None, 'session-1', request_id='req-1', expected_revision=7,
            operation='sidebar', payload={'archived': True})
    assert (exc.value.status_code, exc.value.detail) == (
        503, ('owner_unavailable: control_timeout: Gateway control socket timed out; retry in a moment.'
              if state == 'inaccessible' else f'owner_unavailable: {state}: Gateway is {state}; retry in a moment.'))
    assert len(discoveries) == 5
    assert [call.args[0] for call in sleep.await_args_list] == [0.25, 0.5, 1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,state,reason', [
    ('delete', 'starting', None), ('archive', 'draining', None),
    ('delete', 'inaccessible', 'control_timeout'),
    ('sidebar', 'inaccessible', 'profile_mismatch'),
    ('sidebar', 'inaccessible', 'authorization'),
    ('sidebar', 'inaccessible', 'unsafe_control_permissions')])
async def test_other_operations_and_discovery_failures_do_not_wait(tmp_path, monkeypatch, operation, state, reason):
    request = _request(monkeypatch, tmp_path)
    sleep = AsyncMock()
    discoveries = []

    def discover(home, timeout=2.0):
        discoveries.append(home)
        return GatewayDiscovery(state, reason_code=reason)

    monkeypatch.setattr('hermes_cli.gateway_runtime.discover_gateway_endpoint', discover)
    monkeypatch.setattr(web_server_sessions.asyncio, 'sleep', sleep)

    def refuse_offline(*args, **kwargs):
        raise HTTPException(status_code=503, detail='offline refused')

    monkeypatch.setattr(web_server_sessions, '_mutate_offline_store', refuse_offline)
    with pytest.raises(HTTPException):
        await web_server_sessions._mutate_session_request(
            request, None, 'session-1', request_id='req-1', expected_revision=7,
            operation=operation, payload={})
    sleep.assert_not_awaited()
    assert len(discoveries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('reason,status', [('stale_revision', 409), ('permission_denied', 403),
                                         ('storage_unavailable', 503)])
async def test_recovered_owner_refusal_is_not_retried(tmp_path, monkeypatch, reason, status):
    from hermes_cli.gateway_client import GatewayRPCError

    request = _request(monkeypatch, tmp_path)
    states = iter([GatewayDiscovery('starting'), SimpleNamespace(state='ready', endpoint='owner-endpoint')])
    monkeypatch.setattr('hermes_cli.gateway_runtime.discover_gateway_endpoint', lambda home, timeout=2.0: next(states))
    sleep = AsyncMock()
    rpc = AsyncMock(side_effect=GatewayRPCError(reason))

    @asynccontextmanager
    async def connect(endpoint=None, subject=None):
        yield SimpleNamespace(rpc=rpc)

    monkeypatch.setattr('hermes_cli.gateway_client.connect_gateway', connect)
    monkeypatch.setattr(web_server_sessions.asyncio, 'sleep', sleep)
    with pytest.raises(HTTPException) as exc:
        await web_server_sessions._mutate_session_request(
            request, None, 'session-1', request_id='req-1', expected_revision=7,
            operation='sidebar', payload={'archived': True})
    assert (exc.value.status_code, exc.value.detail) == (status, reason)
    assert sleep.await_count == 1
    assert rpc.await_count == 1
