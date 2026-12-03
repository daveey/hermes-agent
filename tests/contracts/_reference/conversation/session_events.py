"""In-memory reference of the ``session_events`` sideband verbs (no lineage walk: a session's own events)."""

from __future__ import annotations

import copy
import time
from typing import Mapping, Optional, Sequence

from persistence.conversation.messages import SessionEvent
from persistence.core.identity import JsonValue, SessionId

from .messages_base import MessageBase


class SessionEventsMixin(MessageBase):
    def _events(self) -> list[SessionEvent]:
        return self._backend.scope_store(self._backend.scope).setdefault("session_events", [])

    def append_session_event(self, session_id: SessionId, event_kind: str, content: str = "",
                             metadata: Optional[Mapping[str, JsonValue]] = None, *,
                             dedupe_key: Optional[str] = None) -> int:
        if not session_id or not event_kind:
            raise ValueError("a session event needs a session id and an event kind")
        self._require_session(self._backend.scope, session_id)
        events = self._events()
        for event in events:
            if dedupe_key and (event.session_id, event.event_kind, event.dedupe_key) == (session_id, event_kind, dedupe_key):
                return event.id
        event_id = (events[-1].id + 1) if events else 1
        events.append(SessionEvent(id=event_id, session_id=session_id, event_kind=event_kind, content=str(content or ""),
                                   metadata=copy.deepcopy(dict(metadata)) if metadata else None,
                                   dedupe_key=dedupe_key or None, created_at=time.time(), acknowledged=False))
        return event_id

    def session_events(self, session_id: SessionId, *, event_kind: Optional[str] = None, after_id: int = 0,
                       limit: int = 200, include_lineage: bool = True,
                       unacknowledged_only: bool = False) -> tuple[SessionEvent, ...]:
        rows = [e for e in self._events() if e.session_id == session_id and e.id > max(0, after_id)
                and (not event_kind or e.event_kind == event_kind) and not (unacknowledged_only and e.acknowledged)]
        return tuple(rows[:max(1, min(int(limit), 1000))])

    def ack_session_events(self, session_id: SessionId, *, event_ids: Optional[Sequence[int]] = None,
                           upto_id: Optional[int] = None) -> int:
        events, changed = self._events(), 0
        for i, e in enumerate(events):
            if e.session_id != session_id or e.acknowledged:
                continue
            if event_ids and e.id not in set(event_ids) or not event_ids and upto_id is not None and e.id > upto_id:
                continue
            events[i] = SessionEvent(**{**e.as_wire(), "acknowledged": True})
            changed += 1
        return changed
