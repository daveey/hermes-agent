"""A connected owner that misses an RPC deadline is not a failed connection."""
import asyncio
import errno
import json

import pytest
from websockets.asyncio.server import serve

from hermes_cli import gateway_client


@pytest.mark.asyncio
async def test_connected_rpc_timeout_names_method_and_unknown_outcome(monkeypatch):
    requests = []
    received = asyncio.Event()

    async def owner(ws):
        async for raw in ws:
            requests.append(json.loads(raw))
            received.set()  # the mutation has left the client; never call it not-sent

    async with serve(owner, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", f"ws://127.0.0.1:{port}")
        with pytest.raises(gateway_client.GatewayClientError) as caught:
            async with gateway_client.connect_gateway() as client:
                await client.rpc("session.create", _timeout=0.05, secret="not-for-diagnostics")
        assert received.is_set()
        assert isinstance(caught.value, gateway_client.GatewayRPCTimeoutError)
        assert isinstance(caught.value, TimeoutError)
        message = str(caught.value)
        assert "session.create" in message and "outcome is unknown" in message
        assert "connection failed" not in message and "not-for-diagnostics" not in message
        assert len(requests) == 1 and "_timeout" not in requests[0]["params"]
        assert client.pending == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError("caller deadline"), OSError(errno.ENOSPC, "caller write")])
async def test_connected_context_preserves_caller_io_errors(monkeypatch, error):
    async def owner(ws):
        await ws.wait_closed()

    async with serve(owner, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", f"ws://127.0.0.1:{port}")
        with pytest.raises(type(error)) as caught:
            async with gateway_client.connect_gateway():
                raise error
        assert caught.value is error


@pytest.mark.asyncio
async def test_rpc_deadline_override_still_succeeds_without_replay(monkeypatch):
    received = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def owner(ws):
        async for raw in ws:
            request = json.loads(raw)
            requests.append(request)
            received.set()
            await release.wait()
            await ws.send(json.dumps({"id": request["id"], "result": {"ok": True}}))

    async with serve(owner, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", f"ws://127.0.0.1:{port}")
        async with gateway_client.connect_gateway() as client:
            task = asyncio.create_task(client.rpc("session.create", _timeout=5))
            await asyncio.wait_for(received.wait(), 5)
            release.set()
            assert await task == {"ok": True}
    assert len(requests) == 1
