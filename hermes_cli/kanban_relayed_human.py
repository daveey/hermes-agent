"""Verify interactive comment relays against the owning session's canonical transcript.

The session-mentions pre-tool guard additionally excludes plugin-authored nudges.
No caller-supplied author or session argument grants human attribution.
"""
from __future__ import annotations

from gateway.session_context import get_session_env
from hermes_cli import aurora_sessions


_SYNTHETIC_PREFIXES = (
    "[System:", "[System note:", "[Message from another Hermes session",
    "[IMPORTANT: Background process ", "[runtime]", "[/loop wakeup #",
    "[Heartbeat —", "[Your active task list was preserved",
    "[coach]", "[selfheal-probe]", "/",
)


def verify(session_id: str | None, *, worker_task: str = "") -> None:
    """Raise ValueError unless this runtime is relaying a real interactive user turn."""
    from agent.delegation_context import is_delegated_child_process_context

    if worker_task or is_delegated_child_process_context():
        raise ValueError("relays_user_message requires an interactive chat, not a worker or delegate")
    sid = str(session_id or get_session_env("HERMES_SESSION_ID", "")).strip()
    if not sid:
        raise ValueError("relays_user_message requires an interactive session id")
    try:
        page = aurora_sessions.get_messages(
            sid, limit=100, include_ancestors=False, order="latest")
    except aurora_sessions.AuroraSessionsError as exc:
        raise ValueError("relays_user_message: canonical user provenance unavailable") from exc
    if not page or page.get("session_id") != sid:
        raise ValueError("relays_user_message: canonical session not found")
    rows = [row for row in page.get("messages", []) if row.get("role") == "user"]
    row = max(rows, key=lambda r: r["id"]) if rows else None
    if (row is None or row.get("display_kind") not in (None, "", "steer")
            or row.get("_compressed_summary") or not row.get("active", True)
            or row.get("compacted") or not str(row.get("content") or "").strip()
            or str(row.get("content") or "").lstrip().startswith(_SYNTHETIC_PREFIXES)
            or "\n---\n[coach]" in str(row.get("content") or "")):
        raise ValueError("relays_user_message: newest user row is not a typed user reply")
