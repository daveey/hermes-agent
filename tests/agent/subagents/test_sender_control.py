"""Detached children retain commissioning-principal custody across parent turns."""
import contextvars
import json
import queue
import threading
import time

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent.subagents import registry
from agent.subagents.child_run import _register_child
from agent.subagents.continuation import _claim_resume
from gateway.sender_roles.policy import SenderAuthority
from gateway.session_context import current_sender_authority, sender_authority_scope


OWNER = SenderAuthority(role="owner", platform="discord", user_id="owner-id", scope_id="workspace")


@pytest.mark.parametrize("changed", [
    {"role": "member", "user_id": "member-id"}, {"user_id": "another-owner"},
    {"platform": "slack"}, {"scope_id": "another-workspace"},
    {"transport_profile": "another-bot"}, {"standalone_transport": True},
    {"role": "member"}, {"user_id": ""},
])
def test_foreign_turn_cannot_publish_to_detached_owner_child(changed):
    parent = SimpleNamespace(session_id="conversation")
    inbox = queue.Queue()
    observed = queue.Queue()
    child = SimpleNamespace(_subagent_id="sender-child", _delegate_depth=1,
                            _parent_session_id="conversation", session_id="child-history",
                            _delegate_resume={"route": "fixture"}, model="fixture")
    child.steer = lambda text: inbox.put(text) is None
    ready = threading.Event()

    def worker():
        _register_child(child, parent, "private owner recall", owner_session_id=None,
                        owner_transport=None, owner_session_record=None)
        ready.set()
        text = inbox.get(timeout=5)
        observed.put((text, current_sender_authority()))

    with sender_authority_scope(OWNER, None):
        context = contextvars.copy_context()
    thread = threading.Thread(target=context.run, args=(worker,))
    thread.start()
    try:
        assert ready.wait(5)
        # Rebuilt parent, same durable conversation: identity-chain checks cannot save this path.
        rebuilt = SimpleNamespace(session_id="conversation")
        with sender_authority_scope(replace(OWNER, **changed), None):
            result = json.loads(registry._handle_control_action("steer", "sender-child", "foreign recall", rebuilt))
            assert "error" in result
            assert inbox.empty()
            assert not registry.steer_subagent("sender-child", "direct foreign recall")
            assert inbox.empty()
            assert json.loads(registry._handle_control_action("list", None, None, rebuilt))["count"] == 0
        with sender_authority_scope(OWNER, None):
            result = json.loads(registry._handle_control_action("steer", "sender-child", "own recall", rebuilt))
            assert result["status"] == "queued"
        text, authority = observed.get(timeout=5)
        assert text == "own recall" and authority == OWNER
    finally:
        if thread.is_alive():
            inbox.put("cleanup")
        thread.join(5)
        registry._unregister_subagent("sender-child", agent=child)
        registry._recent_subagents.pop("sender-child", None)
    assert not thread.is_alive()


def test_member_can_control_own_child_and_retained_continue():
    member = replace(OWNER, role="member", user_id="member-id")
    parent = SimpleNamespace(session_id="conversation")
    child = SimpleNamespace(session_id="child-history", _delegate_resume={"route": "fixture"},
                            _delegate_parent_ref=lambda: parent, steer=lambda text: True)
    with sender_authority_scope(member, None):
        registry._register_subagent({"subagent_id": "member-child", "agent": child,
                                    "owner_agent_session_id": "conversation"})
        try:
            assert registry.steer_subagent("member-child", "own task")
            # Both public metadata paths must keep the immutable principal private.
            snapshot = next(r for r in registry.list_active_subagents() if r["subagent_id"] == "member-child")
            assert "sender_authority" not in snapshot
            registry._unregister_subagent("member-child", agent=child)
            with sender_authority_scope(OWNER, None):
                spec, error = _claim_resume("member-child", parent)
                assert spec is None and error
            spec, error = _claim_resume("member-child", parent)
            assert spec is not None and spec["session_id"] == "child-history" and error is None
        finally:
            registry._unregister_subagent("member-child", agent=child)
            registry._recent_subagents.pop("member-child", None)


def test_unknown_messaging_principal_cannot_control_even_own_record():
    unknown = replace(OWNER, role="member", user_id="")
    parent = SimpleNamespace(session_id="conversation")
    child = SimpleNamespace(_delegate_parent_ref=lambda: parent, steer=lambda text: True)
    with sender_authority_scope(unknown, None):
        registry._register_subagent({"subagent_id": "unknown-child", "agent": child})
        try:
            assert not registry.steer_subagent("unknown-child", "ambiguous sender")
            assert not registry._owns_subagent_record(registry._active_subagents["unknown-child"], parent)
        finally:
            registry._unregister_subagent("unknown-child", agent=child)
            registry._recent_subagents.pop("unknown-child", None)


def test_unstamped_legacy_record_keeps_native_control_but_refuses_messaging():
    parent = SimpleNamespace(session_id="conversation")
    record = {"owner_agent_session_id": "conversation"}
    with sender_authority_scope(SenderAuthority(role="owner"), None):
        assert registry._owns_subagent_record(record, parent)
    with sender_authority_scope(OWNER, None):
        assert not registry._owns_subagent_record(record, parent)


def test_current_turn_native_platform_does_not_override_messaging_surface(monkeypatch):
    monkeypatch.setenv("HERMES_PLATFORM", "discord")
    with sender_authority_scope(SenderAuthority(role="owner"), None):
        assert registry._sender_control_identity() is not None


def test_durable_restart_preserves_owner_control_and_refuses_other_principal(tmp_path, monkeypatch):
    from agent.subagents import auto_resume, resumable
    from tests.tools.test_delegate_continue import _parent
    from tests.tools.test_delegate_resumable_pins import _run

    parent = _parent()
    run = _run(parent, "durable-sender-child")
    monkeypatch.setattr(resumable, "_child_cwd", lambda run: str(tmp_path))
    monkeypatch.setattr(auto_resume, "enabled", lambda: True)
    path = resumable._db_path_for(parent)
    with sender_authority_scope(OWNER, None):
        resumable.record_start(run)
    stored = resumable._write(path, lambda ledger: ledger.get_subagent(subagent_id=run.subagent_id))
    assert stored.document["sender_authority"]["user_id"] == OWNER.user_id
    record = {**stored.document, "auto_promised": True, "auto_first_stopped_at": time.time()}
    assert resumable._write(path, lambda ledger: resumable._upsert(
        ledger, run.subagent_id, record, state="resumable", pinned=False,
        expires_at=time.time() + 3600, expected=stored))
    stored = resumable._write(path, lambda ledger: ledger.get_subagent(subagent_id=run.subagent_id))
    with sender_authority_scope(replace(OWNER, role="member", user_id="member-id"), None):
        assert resumable.claim(parent, run.subagent_id) == (None, None)
        assert not auto_resume._dismissable(stored, parent)
        assert auto_resume.waiting_entries(parent) == []
    with sender_authority_scope(OWNER, None):
        assert auto_resume._dismissable(stored, parent)
        assert [row["subagent_id"] for row in auto_resume.waiting_entries(parent)] == [run.subagent_id]
        claimed, error = resumable.claim(parent, run.subagent_id)
        assert claimed is not None and error is None
