"""Durable gateway sideband inbox. CP alone owns enrollment and receiving custody."""
from __future__ import annotations

from typing import Any

from persistence.core.errors import PermanentStoreError, SessionRowMissing
from persistence.core.identity import SessionId

from ._transport import quote
from ._base import Context


def _integer(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _bounds(limit: int, include_lineage: bool, after_delivery_id: int = 0) -> None:
    if not _integer(limit, 1) or limit > 1000:
        raise ValueError("limit must be an integer in 1..1000")
    if type(include_lineage) is not bool or not _integer(after_delivery_id):
        raise ValueError("invalid notice scope or delivery cursor")


class AuroraNotices:
    """Mixin of AuroraMessages; no raw history fallback and no local ledger."""

    _ctx: Context

    def _notice_reply(self, session_id: SessionId, out: Any) -> dict[str, Any]:
        if (not isinstance(out, dict) or out.get("session_id") != str(session_id)
                or out.get("profile_name") != self._ctx.profile):
            raise PermanentStoreError("Aurora notice reply has missing/mismatched session or profile")
        return out

    def receive_session_notices(
        self, session_id: SessionId, *, include_lineage: bool = True, limit: int = 200,
    ) -> dict[str, Any]:
        _bounds(limit, include_lineage)
        self._ctx.require_writable()
        out = self._ctx.transport.request(
            "POST", f"/v1/sessions/{quote(session_id)}/notices/receive",
            body={"profile_name": self._ctx.profile, "include_lineage": include_lineage, "limit": limit},
            entity_id=str(session_id), missing=lambda: SessionRowMissing(session_id),
        )
        out = self._notice_reply(session_id, out)
        cursors = out.get("cursors")
        if (not isinstance(cursors, dict) or not cursors
                or not all(isinstance(sid, str) and sid and _integer(cursor) for sid, cursor in cursors.items())
                or not _integer(out.get("materialized_count"))):
            raise PermanentStoreError("Malformed Aurora notice receiving state")
        return out

    def lifecycle_notice_context(self, session_id: SessionId) -> dict[str, Any]:
        """Read recent source notices without acknowledging display or model consumption."""
        out = self._ctx.transport.request(
            "GET", f"/v1/sessions/{quote(session_id)}/notices/context",
            query={"profile_name": self._ctx.profile, "limit": 50},
            entity_id=str(session_id), missing=lambda: SessionRowMissing(session_id),
        )
        out = self._notice_reply(session_id, out)
        rows = out.get("notices")
        if not isinstance(rows, list) or len(rows) > 50 or type(out.get("has_more")) is not bool:
            raise PermanentStoreError("Malformed Aurora lifecycle context")
        for row in rows:
            if (not isinstance(row, dict) or not _integer(row.get("event_id"), 1)
                    or row.get("event_kind") not in ("card.completed", "card.archived", "card.superseded")
                    or not isinstance(row.get("payload"), dict)
                    or not isinstance(row.get("created_at"), str)):
                raise PermanentStoreError("Malformed Aurora lifecycle context row")
        return out

    def session_notices(
        self, session_id: SessionId, *, include_lineage: bool = True, limit: int = 200,
        after_delivery_id: int = 0,
    ) -> dict[str, Any]:
        _bounds(limit, include_lineage, after_delivery_id)
        out = self._ctx.transport.request(
            "GET", f"/v1/sessions/{quote(session_id)}/notices",
            query={"profile_name": self._ctx.profile, "include_lineage": include_lineage,
                   "limit": limit, "after_delivery_id": after_delivery_id},
            entity_id=str(session_id), missing=lambda: SessionRowMissing(session_id),
        )
        out = self._notice_reply(session_id, out)
        rows = out.get("notices")
        if (not isinstance(rows, list) or type(out.get("has_more")) is not bool
                or not _integer(out.get("next_delivery_id"))):
            raise PermanentStoreError("Malformed Aurora notice page")
        cursor = after_delivery_id
        for row in rows:
            if (not isinstance(row, dict) or not _integer(row.get("event_id"), 1)
                    or not _integer(row.get("delivery_id"), cursor + 1)
                    or not isinstance(row.get("session_id"), str) or not row["session_id"]
                    or row.get("event_kind") not in ("card.completed", "card.review", "card.archived", "card.superseded")
                    or not isinstance(row.get("payload"), dict)):
                raise PermanentStoreError("Malformed Aurora notice row")
            cursor = row["delivery_id"]
        if (len(rows) > limit or out["next_delivery_id"] != cursor
                or (out["has_more"] and not rows)):
            raise PermanentStoreError("Malformed Aurora notice pagination")
        return out
