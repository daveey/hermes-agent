"""Creation tolerates a blocked owner, then restores normal heartbeat failure detection."""
import asyncio
from contextlib import asynccontextmanager
import json
import threading

import pytest
from websockets.asyncio.server import serve

from hermes_cli import gateway_chat, gateway_client


def test_typed_disconnect_stays_recoverable_but_rpc_deadline_is_not_replayed():
    from hermes_cli.gateway_owner_restart import _transport_lost
    assert _transport_lost(gateway_client.GatewayRequestUnknownError(gateway_client.DISCONNECTED))
    assert not _transport_lost(gateway_client.GatewayRPCTimeoutError(gateway_client.DISCONNECTED))


@asynccontextmanager
async def independent_owner(monkeypatch, *, refuse=False, lost=False, disconnect=False, ignore_pongs=False):
    """A separate owner loop: blocking it really prevents wire pong processing."""
    ready, release = threading.Event(), threading.Event()
    state = {'requests': [], 'error': None}

    async def owner(ws):
        if ignore_pongs:
            from websockets.frames import Opcode
            send_frame = ws.protocol.send_frame
            ws.protocol.send_frame = lambda frame: None if frame.opcode is Opcode.PONG else send_frame(frame)
        async for raw in ws:
            frame = json.loads(raw)
            state['requests'].append(frame)
            if disconnect:
                await ws.close()
                return
            # Deliberately block ONLY this owned thread, longer than the normal pong budget.
            release.wait(0.3)
            if lost:
                continue
            reply = {'error': {'code': 4001, 'message': 'permission_denied'}} if refuse else {
                'result': {'stored_session_id': 'one-session'}}
            await ws.send(json.dumps({'id': frame['id'], **reply}))

    async def run():
        async with serve(owner, '127.0.0.1', 0, ping_interval=None) as server:
            state['port'] = server.sockets[0].getsockname()[1]
            state['stop'] = asyncio.Event()
            state['loop'] = asyncio.get_running_loop()
            ready.set()
            await state['stop'].wait()

    def main():
        try:
            asyncio.run(run())
        except BaseException as exc:
            state['error'] = exc
            ready.set()

    thread = threading.Thread(target=main)
    thread.start()
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        assert state['error'] is None
        monkeypatch.setenv('HERMES_TUI_GATEWAY_URL', f"ws://127.0.0.1:{state['port']}")
        from websockets.asyncio.client import connect
        real_connect = connect

        def short_heartbeat(*args, **kwargs):
            return real_connect(*args, ping_interval=0.02, ping_timeout=0.02, **kwargs)

        monkeypatch.setattr('websockets.asyncio.client.connect', short_heartbeat)
        yield state
    finally:
        release.set()
        if 'loop' in state:
            state['loop'].call_soon_threadsafe(state['stop'].set)
        await asyncio.to_thread(thread.join, 5)
        assert not thread.is_alive()
        assert state['error'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('refuse', [False, True])
async def test_blocked_owner_creation_restores_ordinary_heartbeat(monkeypatch, refuse):
    monkeypatch.setattr(gateway_chat, 'CREATE_RPC_TIMEOUT', 1)
    async with independent_owner(monkeypatch, refuse=refuse) as state:
        async with gateway_client.connect_gateway() as client:
            original = client.websocket.keepalive_task
            if refuse:
                with pytest.raises(gateway_client.GatewayRPCError, match='permission_denied'):
                    await gateway_chat.create_or_reconcile(client, source='oneshot')
            else:
                assert await gateway_chat.create_or_reconcile(client, source='oneshot') == {
                    'stored_session_id': 'one-session'}
            assert client.websocket.ping_timeout == 0.02
            assert client.websocket.keepalive_task is not original
            # Ordinary RPCs still fail on the normal heartbeat while the owner is blocked.
            with pytest.raises(gateway_client.GatewayClientError, match='disconnected'):
                await client.rpc('runtime.ping', _timeout=1)
    assert [frame['method'] for frame in state['requests']] == ['session.create', 'runtime.ping']


@pytest.mark.asyncio
async def test_creation_rearms_an_already_waiting_pong_deadline(monkeypatch):
    monkeypatch.setattr(gateway_chat, 'CREATE_RPC_TIMEOUT', 1)
    async with independent_owner(monkeypatch, ignore_pongs=True):
        async with gateway_client.connect_gateway() as client:
            waiting = asyncio.Event()
            real_ping = client.websocket.ping

            async def ping(*args, **kwargs):
                waiter = await real_ping(*args, **kwargs)
                waiting.set()
                return waiter

            monkeypatch.setattr(client.websocket, 'ping', ping)
            await asyncio.wait_for(waiting.wait(), 2)
            # Keepalive is awaiting the original short pong deadline right now.
            assert await gateway_chat.create_or_reconcile(client, source='oneshot') == {
                'stored_session_id': 'one-session'}
            assert client.websocket.ping_timeout == 0.02
            with pytest.raises(gateway_client.GatewayClientError, match='disconnected'):
                await client.rpc('runtime.ping', _timeout=1)


@pytest.mark.asyncio
async def test_creation_cancel_restores_keepalive_and_cleans_pending(monkeypatch):
    monkeypatch.setattr(gateway_chat, 'CREATE_RPC_TIMEOUT', 1)
    async with independent_owner(monkeypatch, lost=True) as state:
        async with gateway_client.connect_gateway() as client:
            pending = asyncio.create_task(gateway_chat.create_or_reconcile(client, source='oneshot'))
            try:
                from tests.waiting import wait_until
                await asyncio.to_thread(wait_until, lambda: bool(state['requests']), timeout=5)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert client.websocket.ping_timeout == 0.02
                assert not client.pending
                with pytest.raises(gateway_client.GatewayClientError, match='disconnected'):
                    await client.rpc('runtime.ping', _timeout=1)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    assert sum(frame['method'] == 'session.create' for frame in state['requests']) == 1


@pytest.mark.asyncio
async def test_ambiguous_create_disconnect_retains_exact_identity(monkeypatch):
    monkeypatch.setenv('HERMES_CONTROL_PLANE_RUN_ID', 'native-probe')
    async with independent_owner(monkeypatch, disconnect=True) as state:
        async with gateway_client.connect_gateway() as client:
            with pytest.raises(gateway_client.GatewayClientError) as raised:
                await gateway_chat.create_or_reconcile(client, source='oneshot')
            assert 'unreconciled_session_create request_id=' + state['requests'][0]['params']['request_id'] in str(raised.value)
            assert client.websocket.ping_timeout == 0.02
    assert [frame['method'] for frame in state['requests']] == ['session.create']


@pytest.mark.asyncio
async def test_unanswered_creation_and_exact_resume_remain_bounded(monkeypatch):
    monkeypatch.setattr(gateway_chat, 'CREATE_RPC_TIMEOUT', 0.4)
    async with independent_owner(monkeypatch, lost=True) as state:
        async with gateway_client.connect_gateway() as client:
            with pytest.raises(gateway_client.GatewayClientError, match='unreconciled_session_create'):
                await asyncio.wait_for(gateway_chat.create_or_reconcile(client, source='oneshot'), 2)
            assert client.websocket.ping_timeout == 0.02
            assert not client.pending
    assert [frame['method'] for frame in state['requests']] == ['session.create', 'session.resume']
    assert state['requests'][0]['params']['request_id'] == state['requests'][1]['params']['request_id']
    assert all('_creation_handshake' not in frame['params'] for frame in state['requests'])


@pytest.mark.asyncio
async def test_creation_heartbeat_policy_refuses_unscoped_or_overlapping_use(monkeypatch):
    async with independent_owner(monkeypatch) as state:
        async with gateway_client.connect_gateway() as client:
            for method, params in [('prompt.submit', {'request_id': 'x'}), ('session.resume', {})]:
                with pytest.raises(gateway_client.GatewayClientError, match='Invalid creation handshake'):
                    await client.rpc(method, _timeout=1, _creation_handshake=True, **params)
            client.pending['held'] = asyncio.get_running_loop().create_future()
            try:
                with pytest.raises(gateway_client.GatewayClientError, match='requires an idle client'):
                    await client.rpc('session.create', request_id='x', _timeout=1, _creation_handshake=True)
            finally:
                client.pending.pop('held').cancel()
            assert client.websocket.ping_timeout == 0.02
    assert not state['requests']
