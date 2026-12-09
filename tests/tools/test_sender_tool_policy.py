"""Real store/tool entry points enforce the current verified sender, including explicit reads."""
import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from approval import write_approval as wa
from gateway.sender_roles.policy import SenderAuthority
from gateway.session_context import clear_session_vars, set_session_vars
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages
from tools.memory_tool import MemoryStore, apply_memory_pending, memory_tool
from tools.session_search_tool import session_search


@contextmanager
def sender(role="member", **kw):
    authority = SenderAuthority(role=role, platform="discord", user_id="member-id", standalone_transport=True, **kw)
    tokens = set_session_vars(platform="discord", sender_authority=authority)
    try:
        yield authority
    finally:
        clear_session_vars(tokens)


@pytest.mark.parametrize("role", ["member", "admin"])
@pytest.mark.parametrize("action", ["remove", "patch", "batch"])
def test_non_owner_memory_changes_staged_and_cannot_self_approve(tmp_path, role, action):
    store = MemoryStore()
    store.add("memory", "An existing durable fact")
    payload = {"action": action, "old_text": "existing", "content": "updated"}
    if action == "batch":
        payload = {"operations": [{"action": "remove", "old_text": "existing"},
                                  {"action": "add", "content": "new fact"}]}
    with sender(role):
        result = json.loads(memory_tool(store=store, **payload))
        assert result["staged"] is True
        pending = wa.get_pending(wa.MEMORY, result["pending_id"])
        assert pending["payload"]
        assert apply_memory_pending(pending["payload"], store)["success"] is False
    assert store._entries_for("memory") == ["An existing durable fact"]
    with sender("owner"):
        assert apply_memory_pending(pending["payload"], store)["success"] is True
    assert "An existing durable fact" not in store._entries_for("memory")


def test_owner_memory_unaffected_and_member_add_allowed(tmp_path):
    store = MemoryStore()
    with sender():
        assert json.loads(memory_tool(action="add", content="a durable fact", store=store))["success"]
    with sender("owner"):
        result = json.loads(memory_tool(action="remove", old_text="durable", store=store))
    assert result["success"] and not result.get("staged")
    assert store._entries_for("memory") == []


def test_staging_failure_never_applies(tmp_path, monkeypatch):
    store = MemoryStore()
    store.add("memory", "a durable fact")

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(wa, "stage_write", fail)
    with sender():
        assert not json.loads(memory_tool(action="remove", old_text="durable", store=store))["success"]
    assert store._entries_for("memory") == ["a durable fact"]


def test_member_cron_refused_before_dispatch_owner_unchanged(monkeypatch):
    from tools import cronjob_tools as jobs
    calls = []
    monkeypatch.setitem(jobs._JOBLESS_ACTIONS, "list", lambda a: calls.append(a["action"]) or '{"success": true}')
    with sender():
        result = json.loads(jobs.cronjob(action="list"))
        assert result["success"] is False
        assert "member" in result["error"]
    assert not calls
    # Owner takes the original dispatch path, rather than the sender refusal.
    with sender("owner"):
        assert json.loads(jobs.cronjob(action="list"))["success"]
    assert calls == ["list"]


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("sender-history")
    with open_persistence(profile_scope(home=tmp_path), eager=True) as handle:
        def seed(sid, uid="member-id", **overrides):
            origin = {"platform": "discord", "user_id": uid, "chat_type": "dm"}
            args = {"session_id": sid, "source": "discord", "user_id": uid, "origin": origin}
            args.update(overrides)
            handle.sessions.create(NewSession(**args))
            return seed_messages(handle, sid, {"role": "user", "content": f"needle {sid}"})
        seed("mine")
        seed("theirs", "other-id")
        seed("shared", origin={"platform": "discord", "user_id": "member-id", "chat_type": "group"})
        seed("legacy", origin=None)
        yield handle, seed


@pytest.mark.parametrize("query", ["", "needle"])
def test_member_search_and_browse_only_own_sessions(history, query):
    handle, _ = history
    with sender():
        result = json.loads(session_search(query=query, persistence=handle))
    assert result["success"]
    assert {row["session_id"] for row in result["results"]} == {"mine"}
    assert "theirs" not in json.dumps(result)


@pytest.mark.parametrize("sid", ["theirs", "shared", "legacy", "missing"])
def test_member_explicit_read_and_scoped_search_refuse_foreign(history, sid):
    handle, _ = history
    with sender():
        for query in ("", "needle"):
            result = json.loads(session_search(session_id=sid, query=query, persistence=handle))
            assert result["success"] is False
        assert json.loads(session_search(session_id="mine", persistence=handle))["success"]


@pytest.mark.parametrize("field,value", [
    ("source", "slack"), ("user_id", "other-id"), ("origin", None),
    ("transport_profile", "other-bot"),
    ("origin", {"platform": "slack", "user_id": "member-id", "chat_type": "dm"}),
    ("origin", {"platform": "discord", "user_id": "other-id", "chat_type": "dm"}),
    ("origin", {"platform": "discord", "user_id": "member-id", "chat_type": "group"}),
    ("origin", {"platform": "discord", "user_id": "member-id", "chat_type": "dm", "shared_session": True}),
    ("origin", {"platform": "discord", "user_id": "member-id", "chat_type": "dm", "scope_id": "other-workspace"}),
])
def test_every_ownership_dimension_is_required(history, field, value):
    handle, _ = history
    from tools.session_search_sender import owns_session
    meta = handle.sessions.get("mine")
    with sender() as authority:
        assert owns_session(meta, authority)
        assert not owns_session(replace(meta, **{field: value}), authority)
        assert not owns_session(meta, replace(authority, user_id=""))
        assert not owns_session(None, authority)


def test_scroll_cannot_rebind_to_foreign_lineage(history):
    handle, _ = history
    foreign = handle.messages.read_transcript("theirs")[0].id
    own = handle.messages.read_transcript("mine")[0].id
    with sender():
        assert not json.loads(session_search(session_id="mine", around_message_id=foreign, persistence=handle))["success"]
        missing = json.loads(session_search(session_id="mine", around_message_id=999999, persistence=handle))
        assert not missing["success"]
        assert missing["error"] == "Message not found in this session."
        result = json.loads(session_search(session_id="mine", around_message_id=own, persistence=handle))
        assert result["success"] and result["session_id"] == "mine"


def test_blank_sender_cannot_own_anonymous_rows(history):
    from tools.session_search_sender import owns_session
    handle, _ = history
    meta = replace(handle.sessions.get("mine"), user_id="", origin={
        "platform": "discord", "user_id": "", "chat_type": "dm"})
    with sender() as authority:
        assert not owns_session(meta, replace(authority, user_id=""))


def test_member_cross_profile_refused_before_opening(history, monkeypatch):
    handle, _ = history
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda _: pytest.fail("must refuse before opening another profile"))
    with sender():
        result = json.loads(session_search(profile="foreign-bot", persistence=handle))
    assert result["success"] is False


def test_owner_reads_foreign_history_unchanged(history):
    handle, _ = history
    with sender("owner"):
        result = json.loads(session_search(session_id="theirs", persistence=handle))
    assert result["success"] and "needle theirs" in json.dumps(result)
