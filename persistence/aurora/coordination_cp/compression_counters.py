"""Original compressor counters in the existing four-clock source transaction.

The overload increment uses SQL numeric-prefix addition, not a sanitized rich
record. No lease, transcript, generation or sibling record may change.
"""

from __future__ import annotations

from .transcript_edit import run
from .transcript_rows import increment
from .session_records import SessionRecords


def read(ctx, sid, field, cast, zero):
    if not sid:
        return zero
    row = SessionRecords(ctx, sid).rows.get(sid)
    try:
        return zero if row is None else max(zero, cast(row[field] or zero))
    except (ValueError, TypeError):
        return zero


FIELDS = frozenset(
    {
        "compression_fallback_streak",
        "compression_ineffective_count",
        "compression_overload_streak",
        "compression_recovery_deadline",
    }
)


def normalized(field, value):
    if field == "compression_recovery_deadline":
        try:
            return max(0.0, float(value or 0.0)) or None
        except (ValueError, TypeError):
            return None
    result = max(0, int(value))
    if result >= 2**63:
        raise OverflowError("Python int too large to convert to SQLite INTEGER")
    return result


def reduce(state, sid, field, value, bump):
    row = state.sessions[sid]
    result = increment(row[field], 1) if bump else value
    # The original RETURNING conversion happens inside the transaction. If it
    # fails (e.g. infinity), no partially prepared cell may be published.
    public = int(result) if bump else None
    row[field] = result
    return public


def change(ctx, sid, field, value=None, *, bump=False):
    if not sid:
        return None
    if field not in FIELDS or bump and field != "compression_overload_streak":
        raise ValueError("invalid compression counter operation")
    value = None if bump else normalized(field, value)
    return run(
        ctx,
        sid,
        lambda state: reduce(state, sid, field, value, bump),
        on_missing=lambda state: None,
        operation="compression_counters",
    )
