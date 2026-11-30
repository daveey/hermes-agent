"""Tests for Bug 1C: session_events sideband and zero role='user' injections into interactive chats."""

from __future__ import annotations

import contextlib
import types

import pytest

from hermes_cli.web_routers.sessions import get_session_events_route
from hermes_state import SessionDB
from tui_gateway import notice_guarantee


def test_interactive_session_classification(tmp_path, monkeypatch):
    from hermes_state_session_events import SessionEventsMixin

    monkeypatch.setattr(SessionEventsMixin, "_interactive_sideband_mode_enabled", staticmethod(lambda: True))
    db = SessionDB(tmp_path / "state.db")
    for idx, src in enumerate(("desktop", "tui", "cli", "local")):
        sid = f"int_{idx}"
        db.create_session(sid, src)
        assert db.is_interactive_session(sid) is True
        assert db.should_route_notice_to_sideband(sid) is True

    for idx, src in enumerate(("cron", "kanban", "worker", "api_server", "slack")):
        sid = f"auto_{idx}"
        db.create_session(sid, src)
        assert db.is_interactive_session(sid) is False
        assert db.should_route_notice_to_sideband(sid) is False


def test_session_events_roundtrip_and_kanban_key_union(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_ev"
    db.create_session(sid, "desktop")
    db.append_message(sid, "user", "real prompt")

    ev_id = db.append_session_event(
        sid,
        "kanban_notice",
        "Task t_123 done",
        {"notice_id": "board:t_123:1-2", "kanban_event_keys": ["default:42"]},
    )
    assert ev_id > 0
    # Idempotent notice_id write
    assert db.append_session_event(
        sid,
        "kanban_notice",
        "Task t_123 done",
        {"notice_id": "board:t_123:1-2", "kanban_event_keys": ["default:42"]},
    ) == ev_id

    assert db.kanban_notice_keys_delivered(sid, ["default:42", "default:99"]) == {"default:42"}
    events = db.get_session_events(sid, event_kind="kanban_notice")
    assert len(events) == 1
    assert events[0]["acknowledged"] is False
    assert db.ack_session_events(sid, event_ids=[ev_id]) == 1
    assert db.get_session_events(sid, event_kind="kanban_notice")[0]["acknowledged"] is True

    # messages table contains ONLY the real user message
    assert [m["content"] for m in db.get_messages(sid)] == ["real prompt"]


@pytest.mark.asyncio
async def test_get_session_events_route_returns_sideband(tmp_path, monkeypatch):
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_route"
    db.create_session(sid, "desktop")
    db.append_session_event(sid, "mcp_reload", "[MCP reloaded]", {"added": ["fs"]})

    import hermes_cli.web_routers.sessions as sess_router

    monkeypatch.setattr(sess_router, "_with_db", lambda profile, fn, read_only=True: fn(db))
    monkeypatch.setattr(sess_router, "_serving_profile", lambda profile: profile or "default")
    res = await get_session_events_route(sid)
    assert res["session_id"] == sid
    assert len(res["events"]) == 1
    assert res["events"][0]["event_kind"] == "mcp_reload"


def test_notice_guarantee_wake_routes_interactive_chat_to_sideband(tmp_path, monkeypatch):
    from hermes_state_session_events import SessionEventsMixin

    monkeypatch.setattr(SessionEventsMixin, "_interactive_sideband_mode_enabled", staticmethod(lambda: True))
    db = SessionDB(tmp_path / "state.db")
    sid = "sess_ng"
    db.create_session(sid, "desktop")
    msg_id = db.append_message(sid, "user", "hello")

    import tui_gateway.kanban_unloaded as ku

    @contextlib.contextmanager
    def _find(chat_id):
        yield db, sid if chat_id == sid else (None, None)

    monkeypatch.setattr(ku, "find_session_db", _find)
    monkeypatch.setattr(
        notice_guarantee,
        "server",
        types.SimpleNamespace(_wake_session_turn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not inject role=user"))),
        raising=False,
    )
    assert notice_guarantee._wake(sid, msg_id) == "started"
    assert len(db.get_session_events(sid, event_kind="kanban_closeout")) == 1
    assert [m["content"] for m in db.get_messages(sid)] == ["hello"]
