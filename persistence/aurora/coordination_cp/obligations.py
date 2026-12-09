"""Delivery obligations over the owner-scoped atomic CP profile cut.

No process probes or clocks run in a reducer. The caller supplies liveness and
retry observations; each CAS retry rechecks those observations against fresh rows.
"""
from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Optional

from ...authority.coordination import (
    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS,
    OBLIGATION_RECONNECTED_MARKER, OBLIGATION_RETENTION_SECONDS,
    OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation, FailedObligationRow,
    OwnerStamp, RecordedOwner, RetryCandidate, RetryDue, flood_not_before, is_flood_error,
)
from .profile_graph import ProfileSnapshot, ProfileTransaction

__all__ = ['CPObligations']


def _rows(state: ProfileSnapshot) -> list[dict[str, Any]]:
    return state.gateway['obligations']


def _stamped(row: dict[str, Any], owner: OwnerStamp) -> bool:
    return row['owner_pid'] == owner.pid and row['owner_started_at'] == owner.started_at


def _exhausted(row: dict[str, Any], now: float) -> bool:
    return row['attempts'] >= OBLIGATION_MAX_ATTEMPTS or now - row['created_at'] > OBLIGATION_STALE_AFTER_SECONDS


def _profile(profile: Optional[str]) -> str:
    return 'default' if not profile or profile == 'default' else str(profile)


def _new_row(obligation_id: str, session_key: str, platform: str, chat_id: str,
             thread_id: Optional[str], content: str, adapter_profile: Optional[str],
             now: float, owner: OwnerStamp | None) -> dict[str, Any]:
    return dict(obligation_id=obligation_id, session_key=session_key, platform=platform,
                chat_id=str(chat_id), thread_id=str(thread_id) if thread_id else None, content=content,
                state='pending' if owner else 'attempting', attempts=0, created_at=now, updated_at=now,
                owner_pid=owner.pid if owner else None, owner_started_at=owner.started_at if owner else None,
                last_error=None, adapter_profile=str(adapter_profile).strip() if adapter_profile else 'default')


def _claim(row: dict[str, Any], *, runtime: bool, flood: bool) -> ClaimedObligation:
    marker = OBLIGATION_FLOOD_MARKER if flood else OBLIGATION_RECONNECTED_MARKER if runtime else None
    needs_marker = runtime or row['state'] != 'pending' or row['attempts'] > 0
    return ClaimedObligation(
        obligation_id=row['obligation_id'], session_key=row['session_key'], platform=row['platform'],
        chat_id=row['chat_id'], thread_id=row['thread_id'], content=row['content'],
        profile=row['adapter_profile'] if runtime else row['adapter_profile'] or 'default',
        attempts=row['attempts'] + 1, needs_marker=needs_marker,
        marker=marker if needs_marker else None, runtime_recovery=runtime,
        last_error=(row['last_error'] or None) if runtime else None)


class CPObligations:
    """Complete delivery-obligation facet, composed into CPCoordination later."""

    def __init__(self, transaction: ProfileTransaction) -> None:
        self._gateway_transaction = transaction

    def record_delivery_obligation(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                   thread_id: Optional[str], content: str, adapter_profile: Optional[str] = None,
                                   owner: OwnerStamp) -> None:
        now = time.time()
        new = _new_row(obligation_id, session_key, platform, chat_id, thread_id, content, adapter_profile, now, owner)
        def reduce(state):
            # INSERT OR REPLACE deletes then appends, including insertion-order ties.
            rows = [r for r in _rows(state) if r['obligation_id'] != obligation_id]
            rows.append(dict(new))
            rows = [r for r in rows if not (r['state'] in ('delivered', 'abandoned')
                                            and r['updated_at'] < now - OBLIGATION_RETENTION_SECONDS)]
            if len(rows) > OBLIGATION_MAX_ROWS:
                ordered = sorted(rows, key=lambda r: ({'delivered': 0, 'abandoned': 1}.get(r['state'], 2), r['updated_at']))
                discard = {r['obligation_id'] for r in ordered[:len(rows)-OBLIGATION_MAX_ROWS]}
                rows = [r for r in rows if r['obligation_id'] not in discard]
            state.gateway['obligations'] = rows
        self._gateway_transaction.run(reduce, write=True)

    def record_crash_left_reply(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                thread_id: Optional[str], content: str, since: float,
                                adapter_profile: Optional[str] = None) -> None:
        now = time.time()
        new = _new_row(obligation_id, session_key, platform, chat_id, thread_id, content, adapter_profile, now, None)
        def reduce(state):
            rows = _rows(state)
            if not any(r['obligation_id'] == obligation_id or (r['session_key'] == session_key
                       and r['content'] == content and r['created_at'] >= since) for r in rows):
                rows.append(dict(new))
        self._gateway_transaction.run(reduce, write=True)

    def _update_state(self, obligation_id: str, state: str, error: str = '') -> None:
        now = time.time()
        def reduce(snapshot):
            for row in _rows(snapshot):
                if row['obligation_id'] == obligation_id:
                    row.update(state=state, updated_at=now, last_error=error[:500] if error else None)
        self._gateway_transaction.run(reduce, write=True)

    def mark_obligation_attempting(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, 'attempting')

    def mark_obligation_delivered(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, 'delivered')

    def mark_obligation_failed(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, 'failed', error)

    def release_runtime_obligation_claim(self, *, obligation_id: str, error: str = '', owner: OwnerStamp) -> bool:
        if owner.started_at is None:
            return False
        now = time.time()
        def reduce(state):
            row = next((r for r in _rows(state) if r['obligation_id'] == obligation_id), None)
            if row is None or row['state'] != 'attempting' or not _stamped(row, owner):
                return False
            row.update(state='failed', attempts=max(0, row['attempts']-1), updated_at=now,
                       last_error=error[:500] if error else None)
            return True
        return self._gateway_transaction.run(reduce, write=True)

    def sweep_recoverable_obligations(self, *, now: Optional[float] = None,
                                      deliverable_platforms: Optional[frozenset[str]] = None,
                                      deliverable_targets: Optional[frozenset[tuple[str, str]]] = None,
                                      owner: OwnerStamp,
                                      dead_owners: frozenset[RecordedOwner]) -> tuple[ClaimedObligation, ...]:
        now = now if now is not None else time.time()
        def reduce(state):
            claimed = []
            for row in _rows(state):
                if (row['state'] not in ('pending', 'attempting', 'failed')
                        or RecordedOwner(row['owner_pid'], row['owner_started_at']) not in dead_owners):
                    continue
                if _exhausted(row, now):
                    row.update(state='abandoned', updated_at=now)
                    continue
                if ((deliverable_platforms is not None and row['platform'] not in deliverable_platforms)
                        or (deliverable_targets is not None and (row['platform'], row['adapter_profile']) not in deliverable_targets)):
                    continue
                flood = row['state'] == 'failed' and is_flood_error(row['last_error'])
                if flood and now < flood_not_before(row['updated_at'], row['last_error']):
                    claimed.append(ClaimedObligation(
                        obligation_id=row['obligation_id'], session_key=row['session_key'], platform=row['platform'],
                        chat_id=row['chat_id'], thread_id=row['thread_id'], content=row['content'],
                        profile=row['adapter_profile'] or 'default', attempts=row['attempts'], adopted=True,
                        not_before=flood_not_before(row['updated_at'], row['last_error'])))
                    row.update(owner_pid=owner.pid, owner_started_at=owner.started_at,
                               adapter_profile='default' if row['adapter_profile'] is None else row['adapter_profile'])
                    continue
                claimed.append(_claim(row, runtime=False, flood=flood))
                row.update(owner_pid=owner.pid, owner_started_at=owner.started_at, attempts=row['attempts']+1,
                           updated_at=now, adapter_profile='default' if row['adapter_profile'] is None else row['adapter_profile'],
                           state='attempting', last_error=None if flood else row['last_error'])
            return tuple(claimed)
        return self._gateway_transaction.run(reduce, write=True)

    def sweep_failed_obligations_for_runtime(self, platform: str, *, now: Optional[float] = None,
                                             profile: Optional[str] = None, owner: OwnerStamp,
                                             due: Sequence[RetryDue]) -> tuple[ClaimedObligation, ...]:
        now = now if now is not None else time.time()
        if owner.started_at is None:
            return ()
        expected_profile, due = _profile(profile), tuple(due)
        def reduce(state):
            current = {r['obligation_id']: r for r in _rows(state)}
            claimed = []
            for item in due:
                row = current.get(item.obligation_id)
                if (row is None or row['state'] != 'failed' or row['platform'] != platform
                        or row['adapter_profile'] != expected_profile or not _stamped(row, owner)
                        or (row['updated_at'], row['last_error'], row['attempts']) != (item.updated_at, item.last_error, item.attempts)):
                    continue
                if _exhausted(row, now):
                    row.update(state='abandoned', updated_at=now)
                    continue
                if now < item.not_before:
                    continue
                claimed.append(_claim(row, runtime=True, flood=is_flood_error(row['last_error'])))
                row.update(state='attempting', attempts=row['attempts']+1, updated_at=now, last_error=None)
            return tuple(claimed)
        return self._gateway_transaction.run(reduce, write=True)

    def list_owned_failed_obligations(self, *, owner: OwnerStamp) -> tuple[FailedObligationRow, ...]:
        if owner.started_at is None:
            return ()
        return self._gateway_transaction.run(lambda state: tuple(FailedObligationRow(
            platform=r['platform'], adapter_profile=r['adapter_profile'], updated_at=r['updated_at'],
            last_error=r['last_error'], attempts=r['attempts'], created_at=r['created_at'])
            for r in _rows(state) if r['state'] == 'failed' and _stamped(r, owner)), write=False)

    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
        return self._gateway_transaction.run(lambda state: frozenset(RecordedOwner(r['owner_pid'], r['owner_started_at'])
            for r in _rows(state) if r['state'] in ('pending', 'attempting', 'failed')), write=False)

    def list_runtime_retry_candidates(self, platform: str, *, profile: Optional[str] = None,
                                      owner: OwnerStamp) -> tuple[RetryCandidate, ...]:
        if owner.started_at is None:
            return ()
        expected_profile = _profile(profile)
        return self._gateway_transaction.run(lambda state: tuple(RetryCandidate(
            obligation_id=r['obligation_id'], updated_at=r['updated_at'], last_error=r['last_error'], attempts=r['attempts'])
            for r in _rows(state) if r['state'] == 'failed' and r['platform'] == platform
            and r['adapter_profile'] == expected_profile and _stamped(r, owner)), write=False)
