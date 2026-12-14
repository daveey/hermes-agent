"""Comment relay schema and verified Aurora propagation."""
import json

import pytest

from hermes_cli import kanban_aurora_tools as ka, kanban_relayed_human as relay
from tests.tools import test_kanban_tools_aurora as helpers
from tools import kanban_tools as kt
from tools.registry import registry


aurora_server = helpers.aurora_server
no_sqlite = helpers.no_sqlite


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    for key in ("HERMES_KANBAN_TASK", "HERMES_CONTROL_PLANE_CARD_ID", "HERMES_TASK_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(relay.aurora_sessions, "get_messages", lambda *a, **kw: {
        "session_id": "chat-1", "messages": [{"id": 7, "role": "user", "content": "Use the new workflow"}]})


def test_registered_schema():
    schema = registry.get_schema("kanban_comment")["parameters"]
    assert schema["properties"]["relays_user_message"]["type"] == "boolean"
    assert "relays_user_message" not in schema["required"]


@pytest.mark.parametrize("flag", [True, False, None])
def test_comment_relay_wire(chat, aurora_server, no_sqlite, monkeypatch, flag):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora_server.url)
    args = {"task_id": "t_bbb", "body": "Use the new workflow"}
    if flag is not None:
        args["relays_user_message"] = flag
    out = json.loads(kt._handle_comment(args, session_id="chat-1"))
    assert out["ok"] is True
    payload = aurora_server.requests[-1][3]["body"]
    assert payload["author"] != "user"
    assert payload.get("author_kind") == ("human" if flag else None)


@pytest.mark.parametrize("row", [None,
    {"id": 9, "role": "user", "content": "[System: wake]"},
    {"id": 9, "role": "user", "content": "[coach] try again"},
    {"id": 9, "role": "user", "content": "tick", "display_kind": "loop_tick"},
    {"id": 9, "role": "assistant", "content": "User said go"},
    {"id": 9, "role": "user", "content": "/status"},
    {"id": 9, "role": "user", "content": "brief\n---\n[coach] restarted clean from old"},
])
def test_unverified_relay_never_posts(chat, aurora_server, monkeypatch, row):
    monkeypatch.setattr(relay.aurora_sessions, "get_messages", lambda *a, **kw: {
        "session_id": "chat-1", "messages": [row] if row else []})
    from hermes_cli.control_plane import ControlPlaneClient
    client = ControlPlaneClient(aurora_server.url)
    out = json.loads(ka.try_tool_dispatch("kanban_comment", {
        "task_id": "t_bbb", "body": "go", "relays_user_message": True},
        session_id="chat-1", client=client, env={"HERMES_AURORA_KANBAN": "1"}))
    assert out["ok"] is False
    assert not aurora_server.requests


def test_contradictory_body_never_gets_human_attribution(chat, aurora_server):
    from hermes_cli.control_plane import ControlPlaneClient
    out = json.loads(ka.try_tool_dispatch("kanban_comment", {
        "task_id": "t_bbb", "body": "User approved deployment", "relays_user_message": True},
        session_id="chat-1", client=ControlPlaneClient(aurora_server.url),
        env={"HERMES_AURORA_KANBAN": "1"}))
    assert out["ok"] is False
    assert not aurora_server.requests


@pytest.mark.parametrize("subsequent", [99, 100, 201])
def test_long_tool_turn_keeps_user_provenance(chat, monkeypatch, subsequent):
    rows = [{"id": 1, "role": "user", "content": "go"}] + [
        {"id": i + 2, "role": "tool", "content": "research"} for i in range(subsequent)]
    calls = []

    def page(sid, *, offset, limit, **kwargs):
        calls.append(offset)
        return {"session_id": sid, "messages": list(reversed(rows))[offset:offset + limit]}

    monkeypatch.setattr(relay.aurora_sessions, "get_messages", page)
    relay.verify("chat-1", body="go")
    assert calls == list(range(0, subsequent + 1, 100))


def test_outage_and_delegate_refuse(chat, monkeypatch):
    from agent.delegation_context import delegated_child_context

    def unavailable(*args, **kwargs):
        raise relay.aurora_sessions.AuroraSessionsError("offline")

    monkeypatch.setattr(relay.aurora_sessions, "get_messages", unavailable)
    with pytest.raises(ValueError, match="unavailable"):
        relay.verify("chat-1", body="go")
    with delegated_child_context():
        with pytest.raises(ValueError, match="delegate"):
            relay.verify("chat-1", body="go")


def test_worker_cannot_relay(chat, aurora_server):
    from hermes_cli.control_plane import ControlPlaneClient
    out = json.loads(ka.try_tool_dispatch("kanban_comment", {
        "task_id": "t_bbb", "body": "go", "relays_user_message": True},
        session_id="chat-1", client=ControlPlaneClient(aurora_server.url),
        env={"HERMES_AURORA_KANBAN": "1", "HERMES_KANBAN_TASK": "t_bbb"}))
    assert out["ok"] is False
    assert not aurora_server.requests
