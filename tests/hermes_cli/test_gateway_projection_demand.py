"""Finite CLI consumers withdraw catalogue polling, not their turn subscriptions."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json

import pytest
from websockets.asyncio.server import serve

from hermes_cli import gateway_chat
from hermes_cli.gateway_chat_view import GatewayChatView


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_finite_cli_withdraws_projection_demand_and_still_receives_completion(monkeypatch, capsys, legacy):
    calls = []

    async def peer(ws):
        async for raw in ws:
            request = json.loads(raw)
            method, params = request["method"], request.get("params", {})
            calls.append((method, params))
            if method == "client.capabilities" and legacy:
                reply = {"error": {"code": 4000, "message": "unknown_parameter"}}
            else:
                result = {
                    "client.capabilities": {},
                    "runtime.describe": {},
                    "session.resume": {"stored_session_id": "stored", "execution_generation": 1},
                    "prompt.submit": {"admission_id": "mine"},
                    "prompt.receipt": {"status": "terminal", "result": {"completed": True}},
                }[method]
                reply = {"result": result}
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}))
            if method == "prompt.submit":
                await ws.send(json.dumps({"method": "event", "params": {
                    "type": "message.complete", "session_id": "stored", "admission_id": "mine",
                    "payload": {"text": "finite reply", "outcome": "completed"}}}))

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", f"ws://127.0.0.1:{port}")
        args = argparse.Namespace(resume="stored", query="hello", quiet=True)
        assert await asyncio.wait_for(gateway_chat.run_gateway_chat(args), 5) == 0
    assert calls[0] == ("client.capabilities", {"projection_changes": False})
    assert [method for method, _ in calls].count("prompt.submit") == 1
    assert "finite reply" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_interactive_cli_keeps_legacy_projection_demand(monkeypatch):
    calls = []

    class Peer:
        async def rpc(self, method, **params):
            calls.append(method)
            return {"stored_session_id": "stored"} if method == "session.resume" else {}

    @asynccontextmanager
    async def connected():
        yield Peer()

    async def rendered(self, query, *, oneshot):
        assert not oneshot
        return 0

    monkeypatch.setattr(gateway_chat, "connect_gateway", connected)
    monkeypatch.setattr(GatewayChatView, "run", rendered)
    assert await gateway_chat.run_gateway_chat(argparse.Namespace(resume="stored")) == 0
    assert calls == ["runtime.describe", "session.resume"]
