"""Durable prompt identity transitions on the CP sideband (never transcript rows)."""
from __future__ import annotations

from typing import Mapping, Optional

from persistence.core.errors import CapabilityUnsupported, PermanentStoreError, SessionRowMissing
from persistence.core.identity import JsonValue, SessionId

from ._base import Context
from ._transport import quote


class AuroraSubmissionEvents:
    """The CP append door intentionally accepts prompt.submission only, not lifecycle events."""

    _ctx: Context

    def _validate_submission_page(self, session_id: SessionId, out, after_id: int, limit: int) -> None:
        if (not isinstance(out, dict) or out.get("session_id") != str(session_id)
                or not isinstance(out.get("events"), list) or len(out["events"]) > limit):
            raise PermanentStoreError("Malformed Aurora submission event page")
        cursor = after_id
        for row in out["events"]:
            payload = row.get("payload") if isinstance(row, dict) else None
            if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= cursor
                    or row.get("event_kind") != "prompt.submission" or not isinstance(payload, dict)
                    or payload.get("state") not in {"reserved", "admitted", "refused", "forwarded", "owner_terminal", "consumed"}
                    or not isinstance(payload.get("submission_id"), str) or not payload["submission_id"]
                    or not isinstance(payload.get("nonce"), str) or not payload["nonce"]):
                raise PermanentStoreError("Malformed Aurora submission event row")
            cursor = row["id"]

    def append_session_event(
        self, session_id: SessionId, event_kind: str, content: str = "",
        metadata: Optional[Mapping[str, JsonValue]] = None, *, dedupe_key: Optional[str] = None,
    ) -> int:
        if event_kind != "prompt.submission":
            raise CapabilityUnsupported("aurora:messages.append_session_event:" + event_kind)
        self._ctx.require_writable()
        if not session_id or not isinstance(dedupe_key, str) or not dedupe_key:
            raise ValueError("prompt submission event needs a session and dedupe key")
        out = self._ctx.transport.request(
            "POST", f"/v1/sessions/{quote(session_id)}/events",
            body={"profile_name": self._ctx.profile, "event_kind": event_kind, "content": content,
                  "metadata": dict(metadata or {}), "dedupe_key": dedupe_key},
            entity_id=str(session_id), missing=lambda: SessionRowMissing(session_id),
        )
        event = out.get("event") if isinstance(out, dict) else None
        if (not isinstance(out, dict) or out.get("session_id") != str(session_id)
                or not isinstance(event, dict) or type(event.get("id")) is not int or event["id"] < 1
                or event.get("session_id") != str(session_id) or event.get("event_kind") != event_kind
                or not isinstance(event.get("payload"), dict)
                or event["payload"].get("dedupe_key") != dedupe_key):
            raise PermanentStoreError("Malformed Aurora submission event receipt")
        # A duplicate returns the original row, including its original nonce. The caller must
        # read it back and win that nonce before executing; an HTTP ACK alone is not custody.
        return event["id"]
