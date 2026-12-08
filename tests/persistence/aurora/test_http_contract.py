"""Exercise the assembled Aurora adapter through a real loopback HTTP client."""

import asyncio
import json

import pytest

import persistence_assembly as assembly
from persistence import (
    AuthorityRefusal, CapabilityUnsupported, Conflict, PermanentStoreError,
    SessionRowMissing, TransientStoreError,
)
from persistence.conversation.messages import NewMessage, TranscriptRead, TranscriptView
from persistence.conversation.sessions import (
    NewSession, SessionCountQuery, SessionOrder, SessionQuery, SessionWindow,
)
from persistence.core.admin import AdminUnsupported


@pytest.mark.parametrize("flag", ["HERMES_AURORA_PRIMARY", "HERMES_AURORA_SESSIONS"])
def test_either_flag_selects_remote_without_local_state(physical_control_plane, monkeypatch, no_sqlite, flag):
    cp = physical_control_plane
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    monkeypatch.delenv("HERMES_AURORA_SESSIONS", raising=False)
    monkeypatch.setenv(flag, "1")
    assert not list(cp.home.glob('*.db'))
    assert assembly.store_location(cp.scope) is None
    with assembly.open_persistence(cp.scope, eager=True) as store:
        store.sessions.create(NewSession(session_id="flag-session", source="cli"))
        assert store.sessions.get("flag-session").session_id == "flag-session"
        assert store.messages.append("flag-session", NewMessage(role="user", content="hello")) == 1
        assert store.messages.read_transcript("flag-session")[0].content == "hello"
    assert not list(cp.home.glob('*.db'))
    assert isinstance(assembly.open_store_admin(cp.scope), AdminUnsupported)
    assert not list(cp.home.glob('*.db'))


def test_create_get_and_async_decode_actual_envelopes(store, control_plane):
    cp = control_plane
    sid = "id with spaces/and?punctuation"
    assert store.sessions.create(NewSession(
        session_id=sid, source="cli", model="model-a", cwd="/project",
        user_id="u", model_config={"temperature": 0.5}, system_prompt="system",
    )) == sid
    method, path, query, body = cp.calls[-1]
    assert (method, path, query) == ("PUT", "/v1/sessions/id%20with%20spaces%2Fand%3Fpunctuation", {})
    assert body == {"source": "cli", "profile_name": "work", "model": "model-a",
                    "cwd": "/project", "metadata": {"created_source": "cli", "user_id": "u",
                    "model_config": {"temperature": 0.5}, "system_prompt": "system"}}
    record = store.sessions.get(sid)
    assert (record.session_id, record.profile_name, record.source, record.created_source) == (sid, "work", "cli", "cli")
    assert (record.model, record.cwd, record.user_id, record.system_prompt) == ("model-a", "/project", "u", "system")
    assert record.model_config == {"temperature": 0.5}
    assert record.started_at > 0
    # Exact GET /v1/sessions/{id} is profile-agnostic on the wire; profile isolation is enforced client-side.
    assert cp.calls[-1][2] == {}
    assert asyncio.run(store.aio.sessions.get(sid)).session_id == sid
    assert store.sessions.get("absent") is None


def test_structured_append_uses_string_content_and_metadata(store, control_plane):
    cp = control_plane
    store.sessions.create(NewSession(session_id="structured", source="cli"))
    content = [{"type": "text", "text": "héllo"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}]
    calls = ({"id": "call-1", "type": "function", "function": {"name": "f", "arguments": "{}"}},)
    mid = store.messages.append("structured", NewMessage(
        role="assistant", content=content, tool_calls=calls, message_uid="stable-uid",
        reasoning="because", token_count=11, finish_reason="tool_calls", timestamp=100.0,
    ))
    assert mid == 1
    method, path, query, body = cp.calls[-1]
    assert (method, path, query) == ("POST", "/v1/sessions/structured/messages", {})
    assert body == {"role": "assistant", "channel": "chat", "content": json.dumps(content, ensure_ascii=False),
                    "auto_create_session": False, "profile_name": "work", "message_uid": "stable-uid",
                    "tool_calls": list(calls), "token_count": 11, "finish_reason": "tool_calls", "created_at": 100.0,
                    "metadata": {"content_encoding": "json", "reasoning": "because"}}
    row = store.messages.read_transcript("structured")[0]
    assert row.content == content
    assert row.message_uid == "stable-uid"
    assert row.tool_calls == list(calls)
    assert row.reasoning == "because"
    assert row.token_count == 11
    # Text which happens to be JSON is text unless explicitly marked as structured.
    store.messages.append("structured", NewMessage(role="user", content='[{"text":"literal"}]'))
    assert store.messages.read_transcript("structured")[-1].content == '[{"text":"literal"}]'


def test_update_shapes_and_lineage(store, control_plane):
    cp = control_plane
    for sid in ("root", "tip"):
        cp.sessions[sid] = cp.session_wire(sid, "work")
    cp.lineage["tip"] = ["root", "tip"]
    assert store.sessions.set_title("tip", "Readable title")
    assert cp.calls[-1] == ("PATCH", "/v1/sessions/tip", {},
                            {"title": "Readable title", "metadata": {"title_source": "user"}})
    assert store.sessions.get_title("tip") == "Readable title"
    store.sessions.update_model("tip", "model-b")
    assert cp.calls[-1] == ("PATCH", "/v1/sessions/tip", {}, {"model": "model-b"})
    change = store.sessions.set_archived("tip", True)
    assert change.archived_ids == ("root", "tip")
    assert all(cp.sessions[s]["archived"] for s in ("root", "tip"))
    assert cp.calls[-1][3] == {"archived": True, "metadata": {"auto_archived": False}}
    assert store.sessions.set_pinned("tip", True)
    assert cp.calls[-1][3] == {"pinned": True, "hidden": False}
    assert store.sessions.set_hidden("tip", True)
    assert cp.calls[-1][3] == {"hidden": True}
    assert store.sessions.set_read("tip", True)
    assert cp.calls[-1][3] == {"mark_read": True}
    assert store.sessions.get("tip").model == "model-b"
    assert store.sessions.get("tip").last_read_at is not None
    assert store.sessions.set_hidden("missing", True) is False
    assert store.sessions.set_title("missing", "title") is False


def test_session_list_filters_count_and_paging(store, control_plane):
    cp = control_plane
    for i in range(503):
        cp.sessions[str(i)] = cp.session_wire(str(i), "work", cwd="/project/sub", message_count=3)
    cp.sessions["foreign"] = cp.session_wire("foreign", "other", message_count=3)
    query = SessionQuery(include_archived=True, include_hidden=True, include_children=True,
                         include_subagents=True, include_pinned=False, sources=("cli", "api"),
                         exclude_sources=("tool",), cwd_prefix="/project", min_message_count=2,
                         order=SessionOrder.STARTED_AT)
    rows = store.sessions.list_sessions(query, SessionWindow(limit=None, offset=1))
    assert [entry.session.session_id for entry in rows] == [str(i) for i in range(1, 503)]
    requests = [c for c in cp.calls if c[1] == "/v1/sessions" and c[2].get("limit") != "0"]
    assert requests[0][2] == {"profile_name": "work", "order": "created", "archived": "include",
                             "include_hidden": "true", "include_pinned": "false", "include_children": "true",
                             "include_subagents": "true", "sources": "cli,api", "exclude_sources": "tool",
                             "cwd_prefix": "/project", "min_messages": "2", "limit": "500", "offset": "1"}
    assert requests[1][2]["offset"] == "501"
    assert store.sessions.count_sessions(SessionCountQuery(include_archived=True)) == 503
    assert cp.calls[-1][2]["limit"] == "0"
    before = len(cp.calls)
    assert store.sessions.list_sessions(SessionQuery(), SessionWindow(limit=0)) == ()
    assert len(cp.calls) == before


def test_session_list_and_count_push_local_created_sources_server_side(store, control_plane):
    cp = control_plane
    cp.sessions["s_gui"] = cp.session_wire(
        "s_gui", "work", source="local", created_source="gui", metadata={"created_source": "gui"}, message_count=2
    )
    cp.sessions["s_cli"] = cp.session_wire(
        "s_cli", "work", source="local", created_source="cli", metadata={"created_source": "cli"}, message_count=2
    )
    cp.sessions["s_empty_cs"] = cp.session_wire(
        "s_empty_cs", "work", source="local", created_source="", metadata={"created_source": ""}, message_count=2
    )
    cp.sessions["s_tg"] = cp.session_wire("s_tg", "work", source="telegram", message_count=2)

    cp.calls.clear()
    q = SessionQuery(local_created_sources=("gui", "desktop"))
    entries = store.sessions.list_sessions(q, SessionWindow(limit=5))
    assert [e.session.session_id for e in entries] == ["s_gui", "s_tg"]
    # Single paginated GET (limit=5), never _fetch_all_raw (limit=500).
    assert len(cp.calls) == 1
    assert cp.calls[0][2]["local_created_sources"] == "gui,desktop"
    assert cp.calls[0][2]["limit"] == "5"

    cp.calls.clear()
    total = store.sessions.count_sessions(SessionCountQuery(local_created_sources=("gui", "desktop")))
    assert total == 2
    assert len(cp.calls) == 1
    assert cp.calls[0][2]["local_created_sources"] == "gui,desktop"
    assert cp.calls[0][2]["limit"] == "0"

    # Empty tuple () excludes all source='local' rows via exclude_sources without _fetch_all_raw.
    cp.calls.clear()
    empty_entries = store.sessions.list_sessions(
        SessionQuery(exclude_sources=("tool",), local_created_sources=()), SessionWindow(limit=5)
    )
    assert [e.session.session_id for e in empty_entries] == ["s_tg"]
    assert len(cp.calls) == 1
    assert cp.calls[0][2]["exclude_sources"] == "tool,local"
    assert cp.calls[0][2]["limit"] == "5"


def test_transcript_paging_visibility_latest_and_cursor(store, control_plane):
    cp = control_plane
    cp.sessions["paging"] = cp.session_wire("paging", "work")
    cp.messages = [cp.message_wire(i, "paging", metadata={"active": i % 2 == 1}) for i in range(1, 504)]
    all_rows = store.messages.read_transcript("paging", TranscriptRead(view=TranscriptView.ALL))
    assert [r.id for r in all_rows] == list(range(1, 504))
    assert [c[2]["after_id"] for c in cp.calls if c[1].endswith("/messages")] == ["0", "500"]
    assert [r.id for r in store.messages.read_transcript("paging", TranscriptRead(after_id=498, limit=2))] == [499, 501]
    assert [r.id for r in store.messages.read_transcript("paging", TranscriptRead(latest=True, limit=2, offset=1))] == [499, 501]
    assert [r.id for r in store.messages.read_transcript("paging", TranscriptRead(offset=1, limit=2))] == [3, 5]
    for _, path, query, _ in cp.calls:
        if not path.endswith("/messages"):
            continue
        assert query["profile_name"] == "work"
        assert query["channel"] == "all"
    before = len(cp.calls)
    assert store.messages.read_transcript("paging", TranscriptRead(limit=0)) == ()
    assert len(cp.calls) == before


def test_profile_filter_hides_foreign_messages_even_when_server_returns_rows(store, control_plane):
    cp = control_plane
    cp.sessions["foreign"] = cp.session_wire("foreign", "other")
    cp.messages = [cp.message_wire(1, "foreign", content="private")]
    assert store.sessions.get("foreign") is None
    assert store.messages.read_transcript("foreign") == ()
    assert store.sessions.list_sessions(SessionQuery()) == ()
    assert store.sessions.count_sessions() == 0
    cp.response_overrides[("GET", "/v1/sessions/foreign")] = {"session": cp.sessions["foreign"], "lineage_ids": ["foreign"]}
    assert store.sessions.get("foreign") is None


def test_foreign_session_writes_refuse_without_mutation(store, control_plane):
    cp = control_plane
    cp.sessions["foreign"] = cp.session_wire("foreign", "other")
    with pytest.raises(AuthorityRefusal):
        store.sessions.create(NewSession(session_id="foreign", source="cli"))
    with pytest.raises(AuthorityRefusal):
        store.sessions.create(NewSession(session_id="new", source="cli", profile_name="other"))
    with pytest.raises(SessionRowMissing):
        store.messages.append("foreign", NewMessage(role="user", content="x"))
    store.sessions.update_model("foreign", "replacement")
    assert cp.sessions["foreign"]["model"] is None
    assert not any(call[0] in ("PUT", "PATCH", "POST") for call in cp.calls)


@pytest.mark.parametrize("operation", ["create", "append", "title", "model", "archive", "pin", "hide", "read"])
def test_reader_refuses_writes_without_http(physical_control_plane, operation, no_sqlite):
    cp = physical_control_plane
    with assembly.open_persistence_reader(cp.home) as reader:
        operations = {
            "create": lambda: reader.sessions.create(NewSession(session_id="new", source="cli")),
            "append": lambda: reader.messages.append("s", NewMessage(role="user", content="x")),
            "title": lambda: reader.sessions.set_title("s", "title"),
            "model": lambda: reader.sessions.update_model("s", "model"),
            "archive": lambda: reader.sessions.set_archived("s", True),
            "pin": lambda: reader.sessions.set_pinned("s", True),
            "hide": lambda: reader.sessions.set_hidden("s", True),
            "read": lambda: reader.sessions.set_read("s", True),
        }
        before = len(cp.calls)
        with pytest.raises(PermanentStoreError, match="read-only"):
            operations[operation]()
        assert len(cp.calls) == before
    assert not list(cp.home.glob('*.db'))


def test_reader_reads_and_unsupported_capabilities_never_fall_back(physical_control_plane, no_sqlite):
    cp = physical_control_plane
    from tests.persistence.aurora.test_session_records_physical import row
    owner = ('a' * 32, str(cp.home))
    cp.physical.rows[(owner, 's')] = row('s', profile_name='default')
    with assembly.open_persistence_reader(cp.home) as reader:
        assert reader.sessions.get("s").session_id == "s"
        before = len(cp.calls)
        operations = [lambda: reader.sessions.delete("s", media_root="/unused"),
                      lambda: reader.messages.purge_stale_tool_call_markers()]
        for operation in operations:
            with pytest.raises(CapabilityUnsupported):
                operation()
        # Newly implemented write verbs refuse on a read-only handle before issuing HTTP.
        for write_op in [lambda: reader.sessions.set_read("s", False),
                         lambda: reader.sessions.update_model("s", "model", provider="provider")]:
            with pytest.raises(PermanentStoreError, match="read-only"):
                write_op()
        assert len(cp.calls) == before
        # DISPLAY view is now implemented and reads cleanly over HTTP without SQLite.
        assert reader.messages.read_transcript("s", TranscriptRead(view=TranscriptView.DISPLAY)) == ()
    assert not list(cp.home.glob('*.db'))


@pytest.mark.parametrize("status,error", [(400, AuthorityRefusal), (401, AuthorityRefusal),
    (403, AuthorityRefusal), (409, Conflict), (422, AuthorityRefusal),
    (429, TransientStoreError), (503, TransientStoreError), (500, PermanentStoreError)])
def test_real_http_errors_are_typed_not_empty_results(store, control_plane, status, error):
    control_plane.errors[("GET", "/v1/sessions/broken")] = (status, {"detail": "unavailable"})
    with pytest.raises(error):
        store.sessions.get("broken")


def test_missing_append_is_not_session_creation(store, control_plane):
    with pytest.raises(SessionRowMissing):
        store.messages.append("missing", NewMessage(role="user", content="x"))
    assert "missing" not in control_plane.sessions
    assert not any(call[0] == "POST" for call in control_plane.calls)


def test_message_reactions_wire_contract(store, control_plane):
    cp = control_plane
    cp.response_overrides[("POST", "/v1/sessions/s1/messages/42/reactions")] = {
        "found": True,
        "row_id": 42,
        "reactions": [
            {"emoji": "👍", "author": "user", "at": 1700000001.5},
            {"emoji": "👀", "author": "agent", "at": 1700000002.0, "seen": True},
        ],
    }
    res = store.messages.set_reaction("s1", 42, "👍", author="user")
    assert cp.calls[-1] == (
        "POST",
        "/v1/sessions/s1/messages/42/reactions",
        {},
        {"emoji": "👍", "author": "user", "profile_name": "work"},
    )
    assert res is not None and len(res) == 2
    assert (res[0].emoji, res[0].author, res[0].at, res[0].seen) == ("👍", "user", 1700000001.5, False)
    assert (res[1].emoji, res[1].author, res[1].at, res[1].seen) == ("👀", "agent", 1700000002.0, True)

    cp.response_overrides[("POST", "/v1/sessions/s1/messages/999/reactions")] = {
        "found": False,
        "reactions": None,
    }
    assert store.messages.set_reaction("s1", 999, "👍", author="user") is None

    cp.response_overrides[("POST", "/v1/sessions/s1/messages/reactions/take-unseen")] = {
        "reactions": [
            {"row_id": 42, "role": "assistant", "emoji": "👍", "text": "hello"},
        ],
    }
    unseen = store.messages.take_unseen_reactions("s1", author="user")
    assert cp.calls[-1] == (
        "POST",
        "/v1/sessions/s1/messages/reactions/take-unseen",
        {},
        {"author": "user", "profile_name": "work"},
    )
    assert len(unseen) == 1
    assert (unseen[0].row_id, unseen[0].role, unseen[0].emoji, unseen[0].text) == (42, "assistant", "👍", "hello")


def test_message_reactions_refuse_on_read_only_handle(physical_control_plane, no_sqlite):
    cp = physical_control_plane
    with assembly.open_persistence_reader(cp.home) as reader:
        before = len(cp.calls)
        with pytest.raises(PermanentStoreError, match="read-only"):
            reader.messages.set_reaction("s1", 1, "👍", author="user")
        with pytest.raises(PermanentStoreError, match="read-only"):
            reader.messages.take_unseen_reactions("s1", author="user")
        assert len(cp.calls) == before
