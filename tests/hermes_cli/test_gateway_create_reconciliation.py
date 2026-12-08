"""A missed create reply reconciles the request, never sends another create or prompt."""
import json
import re

import pytest
from websockets.asyncio.server import serve

from hermes_cli import gateway_chat, gateway_client


@pytest.mark.asyncio
@pytest.mark.parametrize('found', [True, False])
async def test_lost_create_reply_reconciles_exact_request(monkeypatch, found):
    requests = []
    snapshot = {'stored_session_id': 'one-session'}

    async def owner(ws):
        async for raw in ws:
            frame = json.loads(raw)
            requests.append(frame)
            if frame['method'] == 'session.create':
                continue  # committed; ACK lost
            assert frame['method'] == 'session.resume'
            reply = {'result': snapshot} if found else {'error': {'code': 4001, 'message': 'not_found'}}
            await ws.send(json.dumps({'id': frame['id'], **reply}))

    async with serve(owner, '127.0.0.1', 0) as server:
        monkeypatch.setenv('HERMES_TUI_GATEWAY_URL', f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}')
        monkeypatch.setenv('HERMES_CONTROL_PLANE_RUN_ID', '11111111-1111-4111-8111-111111111111')
        real_rpc = gateway_client.GatewayClient.rpc

        async def short_create(self, method, **params):
            return await real_rpc(self, method, _timeout=0.05 if method == 'session.create' else 5, **params)

        monkeypatch.setattr(gateway_client.GatewayClient, 'rpc', short_create)
        async with gateway_client.connect_gateway() as client:
            if found:
                assert await gateway_chat.create_or_reconcile(client, source='oneshot') == snapshot
            else:
                with pytest.raises(gateway_client.GatewayClientError, match='unreconciled_session_create request_id=kanban:11111111-1111-4111-8111-111111111111'):
                    await gateway_chat.create_or_reconcile(client, source='oneshot')
    assert [frame['method'] for frame in requests] == ['session.create', 'session.resume']
    request_id = requests[0]['params']['request_id']
    assert re.fullmatch(r'kanban:11111111-1111-4111-8111-111111111111:[0-9a-f]{32}', request_id)
    assert requests[0]['params'] == {'request_id': request_id, 'source': 'oneshot'}
    assert requests[1]['params'] == {'request_id': request_id}


@pytest.mark.asyncio
@pytest.mark.parametrize('run_id', ['vet-native-run-retry1', 'native-run-retry1',
                                  '11111111-1111-4111-8111-111111111111', ''])
async def test_each_launch_has_distinct_creation_identity(monkeypatch, run_id):
    monkeypatch.setenv('HERMES_CONTROL_PLANE_RUN_ID', run_id)
    calls = []

    class Client:
        async def rpc(self, method, **params):
            calls.append((method, params))
            return {'stored_session_id': params['request_id']}

    first = await gateway_chat.create_or_reconcile(Client(), model='quota-exhausted')
    second = await gateway_chat.create_or_reconcile(Client(), model='failover')
    assert first != second
    assert [method for method, _ in calls] == ['session.create', 'session.create']
    for _, params in calls:
        prefix = 'kanban:' + run_id + ':' if run_id else ''
        assert re.fullmatch(re.escape(prefix) + r'[0-9a-f]{32}', params['request_id'])


@pytest.mark.asyncio
@pytest.mark.parametrize('run_id', ['bad\nrun', 'bad run', 'x' * 129, 'run/escape'])
async def test_unsafe_run_identity_refuses_before_creation(monkeypatch, run_id):
    monkeypatch.setenv('HERMES_CONTROL_PLANE_RUN_ID', run_id)

    class Client:
        async def rpc(self, *args, **params):
            pytest.fail('invalid identity reached the gateway')

    with pytest.raises(gateway_client.GatewayClientError, match='Invalid control-plane run ID'):
        await gateway_chat.create_or_reconcile(Client())


@pytest.mark.asyncio
async def test_definitive_create_refusal_is_not_reconciled():
    class Client:
        calls = []

        async def rpc(self, method, **params):
            self.calls.append(method)
            raise gateway_client.GatewayClientError('permission_denied')

    client = Client()
    with pytest.raises(gateway_client.GatewayClientError, match='permission_denied'):
        await gateway_chat.create_or_reconcile(client, source='oneshot')
    assert client.calls == ['session.create']
