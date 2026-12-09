"""An admitted oneshot outlives its viewer socket without resending the work."""
import asyncio
from contextlib import asynccontextmanager
import json
import threading
from types import SimpleNamespace

import pytest

from hermes_cli.gateway_agent import GatewayAgent
from hermes_cli.gateway_client import DISCONNECTED, GatewayClientError, GatewayRPCError
from hermes_cli.gateway_connection import GatewayConnection
from tests.hermes_cli.test_gateway_agent import FakeClient, SID, frame


@pytest.mark.parametrize("pending", [False, True], ids=["completed-offline", "still-running"])
def test_disconnect_reconciles_same_admission(pending):
    clients, streamed = [], []

    class Client(FakeClient):
        async def rpc(self, method, **params):
            if method == "session.resume":
                self.calls.append((method, params))
                if pending:
                    await self.events.put(frame("message.complete", {"text": "partial answer", "outcome": "completed"}))
                return {"session_id": SID, "pending": ([{"admission_id": "adm-1", "status": "started"}]
                                                        if pending else [])}
            return await super().rpc(method, **params)

    @asynccontextmanager
    async def connect():
        client = Client([frame("message.delta", {"text": "partial"}), GatewayClientError(DISCONNECTED)],
                        result={"final_response": "partial answer", "completed": True})
        clients.append(client)
        yield client

    connection = GatewayConnection(connect=connect)
    try:
        connection.start(5)
        agent = GatewayAgent(connection=connection, session_id=SID, stream_delta_callback=streamed.append)
        result = agent.run_conversation("do the work")
        assert not result["failed"] and result["completed"], result
        assert result["final_response"] == "partial answer"
        assert "".join(s for s in streamed if s) == "partial answer"
        calls = [call for client in clients for call in client.calls]
        assert sum(method == "prompt.submit" for method, _ in calls) == 1
        assert any(method == "session.resume" and params["session_id"] == SID for method, params in calls)
        assert all(params["admission_id"] == "adm-1" for method, params in calls if method == "prompt.receipt")
        assert len(clients) == 2
    finally:
        connection.close()


def test_disconnect_retires_client_before_notifying_waiters():
    published, release = threading.Event(), threading.Event()
    clients = []

    class Connection(GatewayConnection):
        def _put_loss(self, error):
            super()._put_loss(error)
            published.set()
            assert release.wait(5), "test did not release connection teardown"

    @asynccontextmanager
    async def connect():
        client = FakeClient([])
        clients.append(client)
        yield client

    connection = Connection(connect=connect)
    try:
        connection.start(5)
        first = connection.client
        connection.loop.call_soon_threadsafe(first.events.put_nowait, GatewayClientError(DISCONNECTED))
        assert published.wait(5)
        # The failed pump is still inside teardown: no caller may reuse its client.
        assert connection.events.get(timeout=5).args == (DISCONNECTED,)
        with pytest.raises(GatewayClientError, match="timed out"):
            connection.start(0.05)
        assert connection.client is None and connection._live is None
        release.set()
        connection.start(5)
        assert connection.client is clients[1] and connection.client is not first
        assert connection.epoch == 2
    finally:
        release.set()
        connection.close()


@pytest.mark.parametrize("status", ["unknown", "refused", "receipt-unknown"])
def test_reconciliation_does_not_invent_completion_or_resubmit(status):
    calls = []

    class Client(FakeClient):
        async def rpc(self, method, **params):
            calls.append(method)
            if method == "session.resume":
                if status == "refused":
                    raise GatewayRPCError("permission_denied")
                if status == "receipt-unknown":
                    return {"pending": []}
                return {"pending": [{"admission_id": "adm-1", "status": "unknown"}]}
            if method == "prompt.receipt" and status == "receipt-unknown":
                return {"status": "unknown"}
            return await super().rpc(method, **params)

    @asynccontextmanager
    async def connect():
        yield Client([GatewayClientError(DISCONNECTED)])

    connection = GatewayConnection(connect=connect)
    try:
        connection.start(5)
        agent = GatewayAgent(connection=connection, session_id=SID)
        result = agent.run_conversation("do the work")
        assert result["failed"] and not result["completed"]
        assert calls.count("prompt.submit") == 1
        assert calls.count("session.resume") == 1
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_real_websocket_loss_reads_receipt_without_second_submit():
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve
    from hermes_cli.gateway_client import GatewayClient

    calls, sockets = [], []

    async def peer(socket):
        sockets.append(socket)
        async for raw in socket:
            request = json.loads(raw)
            method, params = request["method"], request["params"]
            calls.append((method, params))
            result = {}
            if method == "prompt.submit":
                result = {"admission_id": "adm-1", "status": "started", "execution_generation": 7}
            elif method == "session.resume":
                result = {"session_id": SID, "pending": []}
            elif method == "prompt.receipt":
                result = {"status": "terminal", "admission_id": "adm-1",
                          "result": {"final_response": "durable answer", "completed": True}}
            await socket.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}))
            if method == "prompt.submit":
                await socket.send(json.dumps(frame("message.delta", {"text": "durable"})))
                await socket.close(code=1011, reason="injected viewer transport loss")

    async with serve(peer, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]

        @asynccontextmanager
        async def dial():
            async with connect(f"ws://127.0.0.1:{port}") as socket:
                async with GatewayClient(socket) as client:
                    yield client

        connection = GatewayConnection(connect=dial)
        try:
            await asyncio.to_thread(connection.start, 5)
            agent = GatewayAgent(connection=connection, session_id=SID)
            result = await asyncio.wait_for(asyncio.to_thread(agent.run_conversation, "perform one effect"), 10)
            assert not result["failed"] and result["final_response"] == "durable answer", result
            assert len(sockets) == 2
            assert sum(method == "prompt.submit" for method, _ in calls) == 1
            assert any(method == "prompt.receipt" and params["admission_id"] == "adm-1"
                       for method, params in calls)
        finally:
            await asyncio.to_thread(connection.close)


@pytest.mark.parametrize("restores", [True, False], ids=["transient-dial", "bounded-outage"])
def test_reconnect_retries_only_within_its_budget(monkeypatch, restores):
    from hermes_cli import gateway_agent
    from hermes_cli.gateway_agent import _Turn

    now, attempts = [0.0], []
    monkeypatch.setattr(gateway_agent, "time", SimpleNamespace(monotonic=lambda: now[0],
                       sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(gateway_agent, "RECONNECT_SECONDS", 0.2)

    def start(**_):
        attempts.append(True)
        if not restores or len(attempts) == 1:
            raise GatewayClientError("Gateway connection failed; no local fallback")

    connection = GatewayConnection()
    connection.epoch = 2
    monkeypatch.setattr(connection, "start", start)
    agent = GatewayAgent(connection=connection, session_id=SID)
    turn = agent._turn = _Turn(SID)
    monkeypatch.setattr(agent, "_recover", lambda *a, **k: {"_receipt": {"status": "terminal"}})
    now[0] = 0.0  # agent construction may read/advance the deterministic clock
    result = agent._reconnect_turn(turn)
    if restores:
        assert result == {"_receipt": {"status": "terminal"}} and len(attempts) == 2
    else:
        assert isinstance(result, GatewayClientError)
        assert 0.2 <= now[0] <= 0.2 + gateway_agent._POLL
        assert len(attempts) <= 4
    # A replaced session must not even dial the old admission.
    agent.session_id = "another-session"
    before = len(attempts)
    assert agent._reconnect_turn(turn) is None and len(attempts) == before