"""Regression tests for failing fast when tui_gateway has no live UI client for approvals."""

from __future__ import annotations

import threading

import pytest

from approval import gate as approval_mod
from approval import gateway_wait as wait_mod
from tui_gateway import server as tui_server
from tui_gateway import server_requests
from tui_gateway.transport import FanoutTransport


@pytest.mark.parametrize("kind", ["detached", "empty_fanout", "headless_stdio"])
def test_approval_without_live_ui_client_fails_fast_as_notify_failed(monkeypatch, kind):
    """In `serve --isolated` / WS backend mode (`_stdio_is_rpc_channel=False`), an approval prompt
    for a session with no live interactive UI client must raise from notify_cb so
    `_await_gateway_decision` fails closed immediately as `notify_failed` instead of hanging 300s."""
    sid = f"ws-no-client-{kind}"
    transport = {
        "detached": tui_server._detached_ws_transport,
        "empty_fanout": FanoutTransport(),
        "headless_stdio": tui_server._stdio_transport,
    }[kind]
    monkeypatch.setattr(tui_server, "_stdio_is_rpc_channel", False, raising=False)
    tui_server._sessions[sid] = {
        "session_key": sid,
        "transport": transport,
        "history": [],
        "history_lock": threading.Lock(),
    }
    monkeypatch.setattr(wait_mod._ctx, "_fire_approval_hook", lambda name, **kw: None)
    monkeypatch.setattr(
        wait_mod,
        "_poll_event",
        lambda *a, **kw: pytest.fail("_poll_event must not run when no UI client is attached"),
    )
    approval_mod.register_gateway_notify(sid, lambda data: tui_server._emit_approval_request(sid, data))
    try:
        decision = wait_mod._await_gateway_decision(
            sid,
            approval_mod._gateway_notify_cbs[sid],
            {
                "command": "<write to AGENTS.md>",
                "description": "",
                "pattern_key": "protected_instruction_file",
                "pattern_keys": ["protected_instruction_file"],
            },
        )
    finally:
        approval_mod.unregister_gateway_notify(sid)
        tui_server._sessions.pop(sid, None)
    assert decision == {"resolved": False, "choice": None, "notify_failed": True}
    assert sid not in approval_mod._gateway_queues
    assert server_requests.open_requests(sid) == []


def test_approval_for_stdio_tui_session_recognizes_stdio_recipient(monkeypatch):
    """In stdio TUI mode (`_stdio_is_rpc_channel=True`), `_stdio_transport` IS the live UI client."""
    monkeypatch.setattr(tui_server, "_stdio_is_rpc_channel", True, raising=False)
    tui_server._sessions["stdio-live"] = {"session_key": "stdio-live", "transport": tui_server._stdio_transport}
    try:
        assert tui_server._has_live_approval_recipient("stdio-live") is True
    finally:
        tui_server._sessions.pop("stdio-live", None)


def test_host_supervisor_respond_wait_false_sends_without_await_reply(monkeypatch):
    """`respond(..., wait=False)` must send the frame directly without calling `_await_reply`
    so the `compute-host-stdout` reader thread never self-deadlocks waiting for its own ack."""
    from tui_gateway.host_supervisor import HostSupervisor

    sup = object.__new__(HostSupervisor)
    sent: list[dict] = []
    monkeypatch.setattr(sup, "start", lambda: None)
    monkeypatch.setattr(sup, "_send_frame", sent.append)
    monkeypatch.setattr(sup, "_await_reply", lambda *a, **kw: pytest.fail("_await_reply must not be called"))

    res = sup.respond("sid-1", {"frame": {"id": "srq-1", "error": {"code": -32000, "message": "no client"}}}, wait=False)

    assert res["status"] == "sent"
    assert len(sent) == 1
    assert sent[0]["type"] == "respond" and sent[0]["sid"] == "sid-1"
    assert sent[0]["params"]["frame"]["id"] == "srq-1"


def test_compute_host_bridge_detached_approval_replies_nonblocking(monkeypatch):
    """`_relay_compute_host_rpc` runs on `compute-host-stdout` and must reply with `wait=False`
    when an isolated approval request has no live UI client or `write_json` drops it."""
    calls: list[tuple[str, dict, dict]] = []

    class _StubSupervisor:
        def respond(self, sid, params, **kwargs):
            calls.append((sid, params, kwargs))
            return {"status": "sent"}

    monkeypatch.setattr(tui_server, "_stdio_is_rpc_channel", False, raising=False)
    monkeypatch.setattr(tui_server, "_get_compute_host_supervisor", lambda: _StubSupervisor())
    sid = "ch-detached-approval"
    tui_server._sessions[sid] = {
        "session_key": sid,
        "transport": tui_server._detached_ws_transport,
        "history": [],
        "history_lock": threading.Lock(),
    }
    msg = {
        "jsonrpc": "2.0",
        "id": "srq-detached-1",
        "method": "approval",
        "params": {"session_id": sid, "command": "<write to AGENTS.md>"},
    }
    try:
        assert tui_server._relay_compute_host_rpc(msg) is False
        assert "_compute_host_open_request" not in tui_server._sessions[sid]
        assert len(calls) == 1
        assert calls[0][0] == sid
        assert calls[0][2] == {"wait": False}
        assert calls[0][1]["frame"]["id"] == "srq-detached-1"
        assert calls[0][1]["frame"]["error"]["code"] == -32000
    finally:
        tui_server._sessions.pop(sid, None)
