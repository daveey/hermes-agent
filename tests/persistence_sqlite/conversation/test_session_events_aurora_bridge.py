"""Aurora card notices land in ``session_events`` (never the transcript), idempotently on redelivery."""

from __future__ import annotations

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId

from hermes_cli import session_events_bridge as bridge

S = SessionId("aurora-bridge")


class _FakeAurora:
    def __init__(self, events):
        self.events = events
        self.calls = []

    def session_events(self, session_id, *, after=0):
        self.calls.append((session_id, after))
        return [e for e in self.events if e["id"] > after]


def test_pump_delivers_dedupes_and_advances_cursor(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=S, source="desktop"))
    store.messages.append(S, NewMessage(role="user", content="prompt", timestamp=1.0))
    aurora = _FakeAurora([
        {"id": 7, "kind": "status", "card_id": "t_1", "status": "done"},
        {"id": 9, "kind": "comment", "card_id": "t_1", "content": "LGTM"},
    ])

    cursor = bridge.pump(aurora, store.messages, S, remote_session_id="local-abc")
    assert cursor == 9 and aurora.calls == [("local-abc", 0)]
    events = store.messages.session_events(S)
    assert [(e.event_kind, e.content) for e in events] == [
        ("kanban_status", "[kanban] t_1: done"), ("kanban_comment", "LGTM")]
    assert events[0].metadata["card_id"] == "t_1"
    assert [r.content for r in store.messages.read_transcript(S)] == ["prompt"]

    # A lost cursor replays from 0: the dedupe key keeps the sideband exactly-once.
    assert bridge.pump(aurora, store.messages, S, after=0) == 9
    assert len(store.messages.session_events(S)) == 2
    assert bridge.pump(aurora, store.messages, S, after=9) == 9
    assert aurora.calls[-1] == (str(S), 9)
