"""Finite success closes its fresh owner session, not resumable or detached work."""
import asyncio

import pytest

from hermes_cli.gateway_chat_view import GatewayChatView
from tests.fixtures.storage_read import session_row
from tests.gateway.test_local_session_orphan_end import _attach, _create, _owner


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed,outcome,completed,closes", [
    (False, "completed", True, True),
    (True, "completed", True, False),
    (False, "completed", False, False),
    (False, "cancelled", True, False),
    (False, "unknown", True, False),
])
async def test_finite_close_uses_owner_lifecycle(tmp_path, monkeypatch, resumed, outcome, completed, closes):
    authority, finalized = await _owner(tmp_path, monkeypatch)
    ref = _create(authority)
    viewer, snapshot = await _attach(authority, ref.session_id)

    class Peer:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            if method == "prompt.receipt":
                return {"result": {"completed": completed}}
            assert method == "session.detach"
            return await viewer.detach(ref, params)

    view = GatewayChatView(Peer(), snapshot, resumed=resumed)

    async def submit(query):
        view.completions["a"] = {"outcome": outcome, "text": "done"}
        return {"admission_id": "a", "status": "queued"}

    monkeypatch.setattr(view, "submit", submit)
    await view.run("query", oneshot=True)
    row = session_row(authority.persistence, ref.session_id)
    assert bool(row["ended_at"]) is closes
    assert finalized == (["oneshot_complete"] if closes else [])
    authority.persistence.close()


@pytest.mark.asyncio
async def test_blocked_finite_turn_keeps_session_open(tmp_path, monkeypatch):
    authority, finalized = await _owner(tmp_path, monkeypatch)
    ref = _create(authority)
    _, snapshot = await _attach(authority, ref.session_id)

    class Peer:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            pytest.fail("blocked work must not be closed")

    view = GatewayChatView(Peer(), snapshot)

    async def submit(query):
        view.pending = [{"admission_id": "a", "status": "queued"}]
        view.prompts = {"p": {"kind": "approval"}}
        return {"admission_id": "a", "status": "queued"}

    monkeypatch.setattr(view, "submit", submit)
    assert await view.run("query", oneshot=True) == 3
    assert session_row(authority.persistence, ref.session_id)["ended_at"] is None
    assert finalized == []
    authority.persistence.close()
