"""Routing-host explicit-close recovery over one original owner cut.

This is intentionally not ordinary reopen: no queue retirement, archive repair,
legacy marker edits, lease changes or conversation-generation rotation.
"""

from __future__ import annotations

import logging

from ...conversation.sessions import is_explicit_close_reason
from .json_extract import extract
from .transcript_edit import run

logger = logging.getLogger("hermes_state")


def continuation(child, sid):
    raw = child["model_config"]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="surrogateescape")
    for key in ("_branched_from", "_delegate_from", "_reset_from"):
        try:
            marker = extract(raw, key, strict=True)
        except (ValueError, TypeError, IndexError):
            marker = None
        # The original comparator binds a TEXT parameter, not a column with
        # TEXT affinity: numeric JSON 1 must not equal the session id '1'.
        if marker == sid:
            return False
    return child["source"] != "tool"


def reduce(state, sid):
    row = state.sessions[sid]
    reason = row["end_reason"]
    if row["ended_at"] is None or not is_explicit_close_reason(reason):
        return None
    if any(
        child["parent_session_id"] == sid and continuation(child, sid)
        for child in state.sessions.values()
    ):
        return None
    # Original equality UPDATE with end_reason=NULL matches no row, although
    # its public return remains str(None). Preserve that unusual legacy result.
    if reason is not None:
        row.update(ended_at=None, end_reason=None)
    return str(reason)


def reopen(ctx, sid, *, provenance):
    if not sid:
        return None
    reason = run(
        ctx,
        sid,
        lambda state: reduce(state, sid),
        on_missing=lambda state: None,
        operation="session_reopen",
    )
    if reason is not None:
        logger.warning(
            "Session %s carried a stale %r end stamp while %s; cleared so the conversation can "
            "compress and a later close is recorded (#106459)",
            sid,
            reason,
            provenance,
        )
    return reason
