"""Deliver Aurora card notices into a chat's ``session_events`` sideband (never the transcript).

``pump(client, messages, session_id)`` reads ``GET /v1/sessions/{id}/events?after=<cursor>`` and
appends each event with ``MessageRepository.append_session_event``. The dedupe key
``aurora:<event id>`` makes redelivery idempotent, so the cursor may be lost or replayed safely;
the next cursor is the highest Aurora event id delivered (callers keep it in memory).
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional, Protocol, Sequence


EVENT_KIND_PREFIX = "kanban_"


class SessionEventSource(Protocol):  # ControlPlaneClient satisfies this
    def session_events(self, session_id: str, *, after: int = 0) -> list[dict[str, Any]]: ...


def _content(event: Mapping[str, Any]) -> str:
    text = event.get("content") or event.get("summary") or event.get("message")
    if text:
        return str(text)
    card = event.get("card_id") or event.get("task_id") or "?"
    status = event.get("status") or event.get("kind") or "update"
    return f"[kanban] {card}: {status}"


def deliver(messages: Any, session_id: Any, events: Sequence[Mapping[str, Any]]) -> tuple[list[int], int]:
    """Append ``events`` to the session's sideband; returns (local event ids, highest Aurora id)."""
    local_ids: list[int] = []
    cursor = 0
    for event in events:
        try:
            remote_id = int(event.get("id") or 0)
        except (TypeError, ValueError):
            remote_id = 0
        kind = str(event.get("kind") or event.get("event_kind") or "notice")
        metadata = {k: v for k, v in event.items() if k not in ("content", "summary", "message")}
        json.dumps(metadata, default=str)  # refuse non-JSON payloads early, before touching the store
        local_ids.append(messages.append_session_event(
            session_id, EVENT_KIND_PREFIX + kind, _content(event), metadata,
            dedupe_key=f"aurora:{remote_id}" if remote_id else None))
        cursor = max(cursor, remote_id)
    return local_ids, cursor


def pump(client: SessionEventSource, messages: Any, session_id: Any, *, after: int = 0,
         remote_session_id: Optional[str] = None) -> int:
    """One poll: fetch events after ``after`` and deliver them; returns the next cursor."""
    events = client.session_events(str(remote_session_id or session_id), after=after)
    _, cursor = deliver(messages, session_id, events)
    return max(after, cursor)
