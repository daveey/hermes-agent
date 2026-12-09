"""Pure binding/routing payload conversion shared by CP repositories."""
from __future__ import annotations
import json
from typing import Any, Mapping
from ..core.canonical import canonical_json
from ..core.errors import AuthorityRefusal
from ..gateway.routing import RecoveredPeerSession
from ._codec import session_record

def _encode_json(value: Any) -> str:
    try:
        return canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_params") from exc

def _legacy_record_payload(
    *, session_id: str, profile_id: str, principal_id: str, legacy_session_id: str,
) -> dict[str, str]:
    return {
        "session_id": session_id,
        "profile_id": profile_id,
        "principal_id": principal_id,
        "legacy_session_id": legacy_session_id,
    }

def _legacy_record_matches(
    raw: Any,
    *,
    session_id: str,
    profile_id: str,
    principal_id: str,
    legacy_session_id: str,
) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    if raw == session_id:
        return True
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return parsed == _legacy_record_payload(
        session_id=session_id,
        profile_id=profile_id,
        principal_id=principal_id,
        legacy_session_id=legacy_session_id,
    )

def _peer_to_recovered(row: Mapping[str, Any]) -> RecoveredPeerSession:
    origin: Any = None
    if row["origin_json"]:
        try:
            parsed = json.loads(row["origin_json"])
            if isinstance(parsed, dict):
                origin = parsed
        except (ValueError, TypeError):
            origin = None
    wire: dict[str, Any] = {
        "id": row["session_id"],
        "source": row["source"],
        "created_source": row["created_source"],
        "profile_name": row["profile_name"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "end_reason": row["end_reason"],
        "last_activity_at": row["last_activity_at"],
        "metadata": {
            "user_id": row["user_id"],
            "session_key": row["session_key"],
            "chat_id": row["chat_id"],
            "chat_type": row["chat_type"],
            "thread_id": row["thread_id"],
            "display_name": row["display_name"],
            "origin": origin,
            "transport_profile": row["transport_profile"],
        },
    }
    return RecoveredPeerSession(session=session_record(wire), has_messages=False)
