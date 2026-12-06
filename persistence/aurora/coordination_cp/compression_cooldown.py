"""Original cooldown cells, merge-max and verified compensation over CP cuts."""

from __future__ import annotations

import math

from ...conversation.messages import CooldownSnapshot
from ...core.errors import CooldownRestoreRefused
from .original_compression import _order
from .session_records import SessionRecords
from .subagent_rows import real_affinity, text_affinity
from .transcript_edit import run

DEADLINE = "compression_failure_cooldown_until"
ERROR = "compression_failure_error"


def snapshot(ctx, sid):
    row = SessionRecords(ctx, sid).rows.get(sid) if sid else None
    if row is None:
        return CooldownSnapshot(present=False)
    value = row[DEADLINE]
    return CooldownSnapshot(
        present=True,
        until=float(value) if value is not None else None,
        error=row[ERROR],
    )


def deadline(value):
    if type(value) is int and not -(2**63) <= value < 2**63:
        raise OverflowError("Python int too large to convert to SQLite INTEGER")
    value = real_affinity(value)
    if isinstance(value, (int, float)):
        value = float(value)
        return None if math.isnan(value) else value
    return value


def reduce(state, sid, operation, until, error):
    row = state.sessions[sid]
    if operation == "record":
        prior = row[DEADLINE]
        if prior is not None and until is not None and _order(prior) > _order(until):
            until = prior
    row.update({DEADLINE: until, ERROR: error})


def change(ctx, sid, operation, until=None, error=None):
    if not sid:
        return
    until, error = deadline(until), text_affinity(error)
    return run(
        ctx,
        sid,
        lambda state: reduce(state, sid, operation, until, error),
        on_missing=lambda state: None,
        operation="compression_cooldown",
    )


def restore(ctx, sid, saved):
    if not saved.present:
        if snapshot(ctx, sid).present:
            raise CooldownRestoreRefused(
                sid,
                "cannot restore absent compression cooldown row: session now exists",
            )
        return
    change(ctx, sid, "restore", saved.until, saved.error)
    actual = snapshot(ctx, sid)
    # A disappeared session is the original tolerated compensation boundary;
    # a surviving row must be verified, never inferred from an HTTP ACK.
    if actual.present and actual != saved:
        raise CooldownRestoreRefused(
            sid,
            f"compression cooldown rollback verification failed: expected={saved!r}, actual={actual!r}",
        )
