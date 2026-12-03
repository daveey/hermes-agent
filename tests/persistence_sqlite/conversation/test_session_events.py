"""The ``session_events`` sideband on SQLite: events stay out of the transcript, dedupe on their key, read
across the compression lineage, acknowledge, cascade with their session, and serve over
``GET /api/sessions/{id}/events``."""

from __future__ import annotations

import asyncio

import pytest

from persistence import SessionRowMissing
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId

S = SessionId("events")


def _store(backend, scope):
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=S, source="desktop"))
    return store


def test_events_never_enter_the_transcript(backend, scope_a):
    store = _store(backend, scope_a)
    store.messages.append(S, NewMessage(role="user", content="real prompt", timestamp=1.0))
    eid = store.messages.append_session_event(S, "mcp_reload", "[MCP servers reloaded]", {"added": ["fs"]})
    assert eid > 0
    assert [r.content for r in store.messages.read_transcript(S)] == ["real prompt"]
    (event,) = store.messages.session_events(S)
    assert (event.id, event.event_kind, event.content, event.metadata, event.acknowledged) == (
        eid, "mcp_reload", "[MCP servers reloaded]", {"added": ["fs"]}, False)


def test_dedupe_key_makes_redelivery_idempotent(backend, scope_a):
    store = _store(backend, scope_a)
    first = store.messages.append_session_event(S, "kanban_notice", "t_1 done", dedupe_key="board:t_1:7")
    assert store.messages.append_session_event(S, "kanban_notice", "t_1 done", dedupe_key="board:t_1:7") == first
    assert store.messages.append_session_event(S, "kanban_notice", "t_1 done") != first  # no key: no dedupe
    assert len(store.messages.session_events(S, event_kind="kanban_notice")) == 2


def test_filters_and_acknowledgement(backend, scope_a):
    store = _store(backend, scope_a)
    ids = [store.messages.append_session_event(S, kind, str(i)) for i, kind in enumerate(("a", "b", "a", "a"))]
    assert [e.id for e in store.messages.session_events(S, event_kind="a")] == [ids[0], ids[2], ids[3]]
    assert [e.id for e in store.messages.session_events(S, after_id=ids[1], limit=1)] == [ids[2]]
    assert store.messages.ack_session_events(S, event_ids=[ids[0]]) == 1
    assert store.messages.ack_session_events(S, upto_id=ids[2]) == 2
    assert [e.id for e in store.messages.session_events(S, unacknowledged_only=True)] == [ids[3]]
    assert store.messages.ack_session_events(S) == 1
    assert store.messages.session_events(S, unacknowledged_only=True) == ()


def test_missing_session_is_refused(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SessionId("other"), source="cli"))
    with pytest.raises(SessionRowMissing):
        store.messages.append_session_event(SessionId("nope"), "system_notice", "x")


def test_events_go_with_their_session(backend, scope_a, tmp_path):
    store = _store(backend, scope_a)
    store.messages.append_session_event(S, "system_notice", "x")
    store.sessions.delete(S, media_root=str(tmp_path))
    assert store.messages.session_events(S) == ()


def test_events_route_serves_the_sideband(backend, scope_a, monkeypatch):
    import hermes_cli.web_routers.sessions as router

    store = _store(backend, scope_a)
    eid = store.messages.append_session_event(S, "mcp_reload", "[reloaded]")
    monkeypatch.setattr(router, "_with_db", lambda profile, fn, read_only: fn(store))
    monkeypatch.setattr(router, "_serving_profile", lambda profile: profile or "default")
    body = asyncio.run(router.get_session_events(str(S), event_kind=None, after_id=0, limit=200,
                                                 include_lineage=True, unacknowledged_only=False))
    assert body["session_id"] == S and body["profile"] == "default"
    assert [(e["id"], e["event_kind"], e["content"]) for e in body["events"]] == [(eid, "mcp_reload", "[reloaded]")]
    with pytest.raises(Exception) as missing:
        asyncio.run(router.get_session_events("does-not-exist", event_kind=None, after_id=0, limit=200,
                                              include_lineage=True, unacknowledged_only=False))
    assert getattr(missing.value, "status_code", None) == 404
