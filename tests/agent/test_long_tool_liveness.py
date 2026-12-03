"""Tests for long-running tool liveness: Aurora turn-state sync, tool.progress heartbeats, and active_list fields."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.activity_tracking import run_with_activity_heartbeat
from gateway.session_active_list import active_list
from terminal_backends.environment import set_activity_callback, touch_activity_if_due
from tools.context import bound_tool_progress


def test_touch_activity_if_due_emits_tool_progress_and_activity_callback():
    activity_seen: list[str] = []
    progress_seen: list[tuple] = []

    def on_progress(event_type, tool_name, message, args, **kwargs):
        progress_seen.append((event_type, tool_name, message, kwargs))

    set_activity_callback(activity_seen.append)
    try:
        state = {"start": time.monotonic() - 25.0, "last_touch": 0.0, "interval": 10.0}
        with bound_tool_progress(on_progress, "terminal", "call-term-1"):
            touch_activity_if_due(state, "terminal command running")
    finally:
        set_activity_callback(None)

    assert len(activity_seen) == 1
    assert "terminal command running" in activity_seen[0]
    assert "s elapsed)" in activity_seen[0]

    assert len(progress_seen) == 1
    ev_type, tool_name, msg, kwargs = progress_seen[0]
    assert ev_type == "tool.progress"
    assert tool_name == "terminal"
    assert msg == activity_seen[0]
    assert kwargs["tool_call_id"] == "call-term-1"
    assert kwargs["total"] is None


def test_run_with_activity_heartbeat_syncs_waiting_tool_and_emits_progress():
    synced: list[tuple[str, str]] = []
    progress_seen: list[tuple] = []
    touched: list[str] = []

    agent = SimpleNamespace(
        session_id="local-test-sid",
        _touch_activity=touched.append,
    )

    got_progress = threading.Event()

    def on_progress(event_type, tool_name, message, args, **kwargs):
        progress_seen.append((event_type, tool_name, message, kwargs))
        got_progress.set()

    def fake_sync(sid: str, state: str) -> bool:
        synced.append((sid, state))
        return True

    def slow_fn():
        assert got_progress.wait(timeout=2.0), "expected heartbeat tool.progress"
        return "ok"

    with (
        patch("hermes_cli.aurora_sessions_turn.sync_active_turn_state", side_effect=fake_sync),
        patch("agent.activity_tracking.TOOL_ACTIVITY_HEARTBEAT_INTERVAL_S", 0.02),
        bound_tool_progress(on_progress, "terminal", "call-hb-1"),
    ):
        res = run_with_activity_heartbeat(agent, "terminal", slow_fn)

    assert res == "ok"
    assert synced == [("local-test-sid", "waiting_tool"), ("local-test-sid", "running")]
    assert any("tool running: terminal" in m for m in touched)
    assert any(ev[0] == "tool.progress" and ev[3]["tool_call_id"] == "call-hb-1" for ev in progress_seen)


def test_session_active_list_uses_last_activity_at_and_includes_description():
    entry = SimpleNamespace(
        session_id="local-active-1",
        closed=False,
        live=SimpleNamespace(
            controls=SimpleNamespace(snapshot=lambda sid, gen: []),
            event_stream=MagicMock(),
        ),
        handle=SimpleNamespace(
            execution_state="running",
            execution_generation=1,
            ref=SimpleNamespace(session_id="local-active-1"),
        ),
        pending=[],
        row={
            "source": "cli",
            "started_at": 1000.0,
            "ended_at": None,
            "last_activity_at": 1450.0,
            "last_activity_description": "terminal command running (45s elapsed)",
            "active_turn_state": "waiting_tool",
            "message_count": 12,
            "model": "claude-opus-5-5",
            "title": "Test Session",
        },
    )

    async def fake_live_entries(authority, actor):
        return [entry]

    conn = SimpleNamespace(
        authority=MagicMock(),
        actor=SimpleNamespace(capabilities={"session:read"}),
    )

    with (
        patch("gateway.session_live_listing.live_entries", side_effect=fake_live_entries),
        patch("gateway.session_server_requests.open_requests", return_value=[]),
    ):
        result = asyncio.run(active_list(conn, None, {}))

    assert len(result["sessions"]) == 1
    row = result["sessions"][0]
    assert row["status"] == "working"
    assert row["last_active"] == 1450.0
    assert row["last_activity_description"] == "terminal command running (45s elapsed)"
    assert row["active_turn_state"] == "waiting_tool"


def test_finish_turn_state_safe_skips_when_unadmitted():
    from agent.activity_tracking import finish_turn_state_safe

    synced: list[tuple[str, str]] = []
    with patch("hermes_cli.aurora_sessions_turn.sync_active_turn_state", side_effect=lambda s, st: synced.append((s, st)) or True):
        finish_turn_state_safe(False, "local-held-by-other", "timed_out")
        assert synced == []
        finish_turn_state_safe(True, "local-held-by-other", "success")
        assert synced == [("local-held-by-other", "idle")]


def test_live_listing_row_exposes_activity_fields():
    from dataclasses import asdict
    from persistence.conversation.sessions import LiveListingRow, SessionId

    row = LiveListingRow(
        id=SessionId("local-1"),
        source="cli",
        title="t",
        started_at=100.0,
        ended_at=None,
        message_count=3,
        model="claude-opus-5-5",
        hidden=False,
        archived=False,
        runtime_revision=1,
        runtime_generation=1,
        target_ended_at=None,
        last_activity_at=250.0,
        last_activity_description="terminal command running (20s elapsed)",
        active_turn_state="waiting_tool",
    )
    d = asdict(row)
    assert d["last_activity_at"] == 250.0
    assert d["last_activity_description"] == "terminal command running (20s elapsed)"
    assert d["active_turn_state"] == "waiting_tool"
