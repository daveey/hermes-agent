"""Terminal owner replays never start another long-lived relay."""
from contextlib import asynccontextmanager

import pytest

from tests.tui_gateway.test_prompt_submission_identity import live as live  # noqa: PLC0414
from tui_gateway import owner_forward, server


@pytest.mark.asyncio
async def test_terminal_owner_receipt_does_not_relay_an_already_finished_admission(live, monkeypatch):
    sid, key, session, _, _ = live
    server._submission_ledger(session)

    class Client:
        async def rpc(self, method, **kwargs):
            if method == "session.resume":
                return {"session_id": key}
            assert kwargs["submission_id"] == "terminal-id"
            return {"status": "terminal", "admission_id": "finished"}

    @asynccontextmanager
    async def connect(*args):
        yield Client()

    monkeypatch.setattr(owner_forward, "connect_owner", connect)
    relay = owner_forward._Relay(sid, session, key, None, None, "done", server._emit, "terminal-id")
    relayed = []

    async def record(*args):
        relayed.append(args)

    monkeypatch.setattr(relay, "_relay", record)
    await relay._run()
    assert relay.admitted.result()["status"] == "terminal"
    assert not relayed, "no future message.complete will arrive for an already terminal replay"
