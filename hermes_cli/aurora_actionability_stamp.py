"""Park-time escalation deadlines and wake backstops for Aurora cards. [daveey]

The SQLite board freezes an administrative deadline into the parking event (``kanban_actionability_creation``);
Aurora cards have no such event, so the stranded census saw every parked Aurora card as
``escalation_deadline_missing``. The parking tool now writes the same policy once, at park time, into
``metadata.actionability_deadline``; the census reads it back and binds it to the status (and park clock) it was
stamped for. Nothing here backfills, sweeps or renews: a stamp is written only by the park that owns it.
"""
from __future__ import annotations

from datetime import UTC, datetime
import logging
from typing import Any, Mapping

_log = logging.getLogger(__name__)

KEY = 'actionability_deadline'
SCHEDULE_GRACE_S = 600  # scheduled-wake-grace-v1: the wake plus ten minutes, as on SQLite
ADMIN_REVIEW_S = 86400  # blocked-admin-review-v1 / a todo dependency wait: one day from the park
WAKE_BACKSTOP_S = 86400  # a park with no clock of its own gets a fixed 24 h clock fallback at park time
BLOCK_SLACK_S = 120  # the stamp is written just after the block lands; a later re-block is a new episode


def iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def epoch(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    stamp = int(parsed.timestamp())
    return stamp if stamp > 0 else None


def wake_backstop(until: str, *, now: int) -> str:
    """The park's own clock, or the fixed 24 h fallback when it named none (probe or card waits included)."""
    return until if epoch(until) else iso(now + WAKE_BACKSTOP_S)


def policy(status: str, *, kind: str, now: int, wake_at: int | None = None, parents: bool = False) -> dict | None:
    """The deadline record a park writes, or None when the landing status needs none (a runnable card)."""
    if status == 'scheduled':
        if not wake_at:
            return None
        deadline, name = wake_at + SCHEDULE_GRACE_S, 'scheduled-wake-grace-v1'
    elif status == 'blocked':
        # The control plane lands a card with unmet parents as blocked/dependency (create and link alike); it never
        # lands one in todo, so a todo stamp could only be borrowed by a later, unrelated todo episode.
        deadline, name = now + ADMIN_REVIEW_S, 'dependency-wait-v1' if parents else 'blocked-admin-review-v1'
    else:
        return None
    return {'version': 1, 'policy': name, 'status': status, 'source_kind': kind, 'stamped_at': now,
            'wake_at': wake_at, 'deadline_at': deadline, 'execution_authority': False}


def stamp(cli, tid: str, status: str, *, kind: str, actor: str, now: int, wake_at: int | None = None,
          parents: bool = False, extra: Mapping[str, Any] | None = None) -> dict | None:
    """Write the park's deadline once (plus any ``extra`` park metadata). A failed write is logged, never fatal:
    the park already landed, and the census then reports the deadline as missing rather than inventing one."""
    record = policy(status, kind=kind, now=now, wake_at=wake_at, parents=parents)
    if record is None:
        return None
    from hermes_cli import aurora_kanban as ak
    try:
        ak.patch_card(tid, {'metadata': {**(extra or {}), KEY: record}}, actor=actor, client=cli)
    except ak.AuroraKanbanError:
        _log.warning('aurora: escalation deadline not recorded for %s', tid, exc_info=True)
        return None
    return record


def read(card: Mapping[str, Any], meta: Mapping[str, Any]) -> int | None:
    """The stamped deadline when it belongs to the card's current park, else None (never inferred)."""
    record = meta.get(KEY)
    if not isinstance(record, dict) or record.get('version') != 1 or record.get('status') != card.get('status'):
        return None
    deadline = record.get('deadline_at')
    stamped = record.get('stamped_at')
    if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline <= 0:
        return None
    if isinstance(stamped, bool) or not isinstance(stamped, int) or stamped <= 0:
        return None
    if card.get('status') == 'scheduled':
        # Bound to the park's own clock: a later park that moved the wake is another episode.
        if record.get('wake_at') != epoch(meta.get('scheduled_until')):
            return None
    elif card.get('status') == 'blocked':
        blocked_at = epoch(card.get('blocked_at'))
        if blocked_at and blocked_at > stamped + BLOCK_SLACK_S:
            return None
    return deadline
