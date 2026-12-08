"""Best-effort Aurora active_turn_state synchronization for session turn leases."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote as _url_quote

logger = logging.getLogger(__name__)

_VALID_TURN_STATES = frozenset({"idle", "running", "waiting_tool", "failed"})


def sync_active_turn_state(session_id: str, state: str, *, last_turn_error: str | None = None) -> bool:
    """Best-effort PATCH of ``sessions.active_turn_state`` in Aurora. Never raises.

    Returns False quietly on 404 (e.g. turn-1 lease acquired before the session row is
    created; ``_insert_session_row`` stamps ``active_turn_state='running'`` on insert).
    ``last_turn_error`` must already be credential-redacted and prompt-echo-stripped.
    Terminal states publish the cause with the state in one PATCH; a new running
    turn clears the previous cause. Tool-wait heartbeats leave it untouched.
    """
    if not session_id or state not in _VALID_TURN_STATES:
        return False
    from hermes_cli.aurora_sessions import (
        _get_client,
        _write_timeout,
        invalidate_session_cache,
        is_aurora_primary_enabled,
        is_aurora_sessions_enabled,
    )

    if not (is_aurora_primary_enabled() or is_aurora_sessions_enabled()):
        return False
    payload: dict[str, Any] = {"active_turn_state": state}
    if state != "waiting_tool":
        payload["metadata"] = {
            "last_turn_error": (last_turn_error or "").strip()[:300] or None
            if state == "failed" else None,
        }
    try:
        resp = _get_client().patch(
            f"/v1/sessions/{_url_quote(str(session_id), safe='')}",
            json=payload,
            timeout=_write_timeout(),
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        return True
    except Exception as exc:  # health: allow BLE001 -- best-effort turn-state PATCH must never fail turn execution
        logger.debug(
            "Aurora PATCH /v1/sessions/%s active_turn_state=%s failed: %s",
            session_id,
            state,
            exc,
            exc_info=True,
        )
        return False
