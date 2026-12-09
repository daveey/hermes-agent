"""Complete delegation facet over the original atomic four-domain CP graph.

No SQL callbacks, sessions facade, liveness probes or HTTP retries. Recovery of
both ledger tables and delivery-state changes publish together, or not at all.
"""
from __future__ import annotations

import json
import time
from collections.abc import Sequence
from typing import Literal

from ...authority.coordination import (
    COMPLETION_DELIVERIES, DELEGATION_CLAIM_STALE_SECONDS, DELEGATION_FAILURE_WINDOW_SECONDS,
    DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_MAX_DURABLE_PENDING, DELEGATION_MAX_RETAINED_TERMINAL,
    DELEGATION_ORPHAN_STALE_SECONDS, DELEGATION_RETENTION_SECONDS, DelegationRecord, DelegationRecovery,
    DeliveryState, FinishedDelegationRow, InflightDelegation, OrphanCompletion, OwnerStamp,
    PendingCompletion, RecordedOwner,
)
from ...authority.subagents import SubagentLimits, SubagentRecovery
from ...core.errors import AuthorityRefusal
from ...core.identity import DelegationId, JsonValue, SessionId
from persistence.authority.coordination_rules import _json_object, _past_replay_age
from . import subagent_rows
from .json_extract import extract
from .json_numeric import real_text
from .transaction import GraphSnapshot, GraphTransaction

__all__ = ['CPDelegations']


def rows(state: GraphSnapshot):
    return state.ledger['delegations']


def find(state: GraphSnapshot, did: str):
    return next((r for r in rows(state) if r['delegation_id'] == did), None)


def pending(row) -> bool:
    return row['state'] != 'running' and row['delivery_state'] == 'pending' and row['event_json'] is not None


def orphan(row, now: float) -> bool:
    return (pending(row) and row['updated_at'] < now-DELEGATION_ORPHAN_STALE_SECONDS
            and (row['delivery_claim'] is None or row['delivery_claimed_at'] is not None
                 and row['delivery_claimed_at'] < now-DELEGATION_CLAIM_STALE_SECONDS))


def replay_order(row):
    # SQLite's ASC NULL placement is before every nonnull timestamp.
    return (row['completed_at'] is not None, row['completed_at'] or 0, row['delegation_id'])


def offer(row) -> PendingCompletion:
    return PendingCompletion(delegation_id=DelegationId(row['delegation_id']), event=json.loads(row['event_json']),
                             completed_at=row['completed_at'], dispatched_at=row['dispatched_at'])


def clear_claim(row, now: float, delivery: str) -> None:
    row.update(delivery_state=delivery, delivery_claim=None, delivery_claimed_at=None, updated_at=now)


def replay(candidates, now: float) -> tuple[PendingCompletion, ...]:
    offered = []
    for row in candidates:
        if _past_replay_age(now, row['completed_at'], row['dispatched_at']):
            clear_claim(row, now, 'dropped')
        else:
            offered.append(offer(row))
    return tuple(offered)


def eligible(row, exclude_ids, dead_owners, lost_ids) -> bool:
    did = row['delegation_id']
    return did in lost_ids or did not in exclude_ids and RecordedOwner(pid=row['owner_pid'], started_at=row['owner_started_at']) in dead_owners


class CPDelegations:
    def __init__(self, transaction: GraphTransaction) -> None:
        self._ledger_transaction = transaction

    def record_delegation_dispatch(self, *, delegation_id: DelegationId, origin_session: str,
            origin_ui_session_id: str, parent_session_id: SessionId | None, dispatched_at: float,
            owner: OwnerStamp, task: JsonValue, origin_session_id: str = '') -> None:
        now, raw = time.time(), json.dumps(task)
        def reduce(state):
            rows(state)[:] = [r for r in rows(state) if r['delegation_id'] != delegation_id]
            rows(state).append(dict(delegation_id=delegation_id, origin_session=origin_session,
                origin_ui_session_id=origin_ui_session_id, parent_session_id=parent_session_id,
                state='running', dispatched_at=dispatched_at, completed_at=None, updated_at=now,
                event_json=None, result_json=None, delivery_state='pending', delivery_attempts=0,
                delivered_at=None, owner_pid=owner.pid, owner_started_at=owner.started_at,
                task_json=raw, owner_execution_id=None, delivery_claim=None, delivery_claimed_at=None,
                origin_session_id=origin_session_id))
        self._ledger_transaction.run(reduce, write=True)

    def record_delegation_completion(self, *, delegation_id: DelegationId, state: str, completed_at: float,
            event: JsonValue, result: JsonValue, delivery: Literal['pending', 'delivered'] = 'pending') -> None:
        if delivery not in COMPLETION_DELIVERIES:
            raise AuthorityRefusal('invalid_params', field='delivery')
        now, event_raw, result_raw = time.time(), json.dumps(event), json.dumps(result)
        def reduce(snapshot):
            row = find(snapshot, delegation_id)
            if row is not None:
                row.update(state=state, completed_at=completed_at, updated_at=now, event_json=event_raw,
                           result_json=result_raw, delivery_state=delivery)
        self._ledger_transaction.run(reduce, write=True)

    def record_unit_child(self, *, delegation_id: DelegationId, entry: JsonValue) -> None:
        now = time.time()
        def reduce(state):
            row = find(state, delegation_id)
            if row is None or row['state'] != 'running':
                return
            partial = json.loads(row['result_json'] or '{}') or {}
            assert isinstance(entry, dict)
            results = [r for r in partial.get('results') or [] if r.get('task_index') != entry.get('task_index')]
            results.append(entry)
            row.update(result_json=json.dumps({'results': results, 'partial': True}), updated_at=now)
        self._ledger_transaction.run(reduce, write=True)

    def recover_abandoned_delegations(self, *, recoveries: Sequence[DelegationRecovery],
            subagent_recoveries: Sequence[SubagentRecovery] = (), limits: SubagentLimits | None = None) -> int:
        now = time.time()
        def reduce(state):
            subagent_rows.recover(state, subagent_recoveries, limits, now)
            count = 0
            for recovery in recoveries:
                row = find(state, recovery.delegation_id)
                if row is not None and row['state'] == recovery.expected_state and row['updated_at'] == recovery.expected_updated_at:
                    row.update(state='unknown', completed_at=recovery.completed_at, updated_at=now,
                        event_json=json.dumps(recovery.event), result_json=json.dumps(recovery.result), delivery_state=recovery.delivery)
                    count += 1
            return count
        return self._ledger_transaction.run(reduce, write=True)

    def prune_delegation_ledger(self) -> None:
        now = time.time()
        def reduce(state):
            units = (extract(r['record_json'], 'unit_id') for r in subagent_rows.rows(state)
                     if r['state'] in ('resumable', 'expired') and subagent_rows.owed(r))
            # The left SQL column has TEXT affinity even when the JSON value
            # is numeric/boolean. Keep that coercion, not Python set equality.
            kept = {real_text(unit) if isinstance(unit, float) else str(unit) for unit in units if unit is not None}
            candidates = rows(state)
            candidates[:] = [r for r in candidates if not (r['delivery_state'] == 'delivered'
                and r['updated_at'] < now-DELEGATION_RETENTION_SECONDS and r['delegation_id'] not in kept)]
            terminal = [r for r in candidates if r['state'] != 'running' and r['delegation_id'] not in kept]
            terminal.sort(key=lambda r: (r['delivery_state'] != 'delivered', r['updated_at']))
            deleted = {r['delegation_id'] for r in terminal[:max(0, len(terminal)-DELEGATION_MAX_RETAINED_TERMINAL)]}
            candidates[:] = [r for r in candidates if r['delegation_id'] not in deleted]
            pendings = sorted((r for r in candidates if r['state'] != 'running' and r['delivery_state'] == 'pending'), key=lambda r: r['updated_at'])
            deleted = {r['delegation_id'] for r in pendings[:max(0, len(pendings)-DELEGATION_MAX_DURABLE_PENDING)]}
            candidates[:] = [r for r in candidates if r['delegation_id'] not in deleted]
        self._ledger_transaction.run(reduce, write=True)

    def take_replayable_completions(self) -> tuple[PendingCompletion, ...]:
        now = time.time()
        return self._ledger_transaction.run(lambda s: replay(sorted((r for r in rows(s) if pending(r)), key=replay_order), now), write=True)

    def has_replayable_completions(self) -> bool:
        return self._ledger_transaction.run(lambda s: any(pending(r) for r in rows(s)), write=False)

    def sweep_orphaned_completions(self, *, now: float, exclude_ids: frozenset[DelegationId] = frozenset(),
            dead_owners: frozenset[RecordedOwner], lost_ids: frozenset[DelegationId] = frozenset()) -> tuple[PendingCompletion, ...]:
        def reduce(state):
            candidates = []
            for row in sorted((r for r in rows(state) if orphan(r, now)), key=replay_order):
                if not eligible(row, exclude_ids, dead_owners, lost_ids):
                    continue
                if (row['delivery_attempts'] or 0) >= DELEGATION_MAX_DELIVERY_ATTEMPTS:
                    clear_claim(row, now, 'dropped')
                else:
                    candidates.append(row)
            return replay(candidates, now)
        return self._ledger_transaction.run(reduce, write=True)

    def list_orphan_completion_offers(self, *, now: float, exclude_ids: frozenset[DelegationId] = frozenset(),
            dead_owners: frozenset[RecordedOwner], lost_ids: frozenset[DelegationId] = frozenset()) -> tuple[PendingCompletion, ...]:
        return self._ledger_transaction.run(lambda s: tuple(offer(r) for r in sorted(rows(s), key=replay_order)
            if orphan(r, now) and eligible(r, exclude_ids, dead_owners, lost_ids)
            and (r['delivery_attempts'] or 0) < DELEGATION_MAX_DELIVERY_ATTEMPTS
            and not _past_replay_age(now, r['completed_at'], r['dispatched_at'])), write=False)

    def list_orphan_completion_owners(self, *, now: float) -> frozenset[RecordedOwner]:
        return self._ledger_transaction.run(lambda s: frozenset(RecordedOwner(pid=r['owner_pid'], started_at=r['owner_started_at'])
            for r in rows(s) if orphan(r, now)), write=False)

    def list_orphan_completions(self, *, now: float) -> tuple[OrphanCompletion, ...]:
        return self._ledger_transaction.run(lambda s: tuple(OrphanCompletion(delegation_id=DelegationId(r['delegation_id']),
            owner=RecordedOwner(pid=r['owner_pid'], started_at=r['owner_started_at']), updated_at=r['updated_at'])
            for r in sorted(rows(s), key=replay_order) if orphan(r, now)), write=False)

    def mark_delegation_delivered(self, *, delegation_id: DelegationId) -> bool:
        now = time.time()
        def reduce(state):
            row = find(state, delegation_id)
            if row is None or row['delivery_state'] == 'delivered':
                return False
            row.update(delivery_state='delivered', delivered_at=now, updated_at=now)
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def claim_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        now = time.time()
        def reduce(state):
            row = find(state, delegation_id)
            if row is None:
                return True
            if (row['delivery_state'] != 'pending' or row['delivery_claim'] is not None
                    and (row['delivery_claimed_at'] is None or row['delivery_claimed_at'] >= now-DELEGATION_CLAIM_STALE_SECONDS)):
                return False
            row.update(delivery_claim=claim_id, delivery_claimed_at=now, delivery_attempts=row['delivery_attempts']+1, updated_at=now)
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def _settle_delivery(self, did: str, claim: str, action: str) -> bool:
        now = time.time()
        def reduce(state):
            row = find(state, did)
            if row is None or row['delivery_state'] != 'pending' or row['delivery_claim'] != claim:
                return False
            delivery = 'pending'
            if action == 'complete':
                delivery = 'delivered'
                row['delivered_at'] = now
            elif action == 'drop' or action == 'release' and row['delivery_attempts'] >= DELEGATION_MAX_DELIVERY_ATTEMPTS:
                delivery = 'dropped'
            elif action == 'defer':
                row['delivery_attempts'] = max(0, row['delivery_attempts']-1)
            clear_claim(row, now, delivery)
            return True
        return self._ledger_transaction.run(reduce, write=True)

    def release_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._settle_delivery(delegation_id, claim_id, 'release')

    def defer_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._settle_delivery(delegation_id, claim_id, 'defer')

    def drop_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._settle_delivery(delegation_id, claim_id, 'drop')

    def complete_delivery(self, *, delegation_id: DelegationId, claim_id: str) -> bool:
        return self._settle_delivery(delegation_id, claim_id, 'complete')

    def reopen_admitted_completion(self, *, delegation_id: DelegationId) -> PendingCompletion | None:
        now = time.time()
        def reduce(state):
            row = find(state, delegation_id)
            if row is None or row['delivery_state'] != 'delivered':
                return None
            if row['delivery_attempts'] >= DELEGATION_MAX_DELIVERY_ATTEMPTS:
                row.update(delivery_state='dropped', updated_at=now)
                return None
            if row['event_json'] is None:
                return None
            row.update(delivery_state='pending', delivered_at=None, updated_at=now)
            offered = replay([row], now)
            return offered[0] if offered else None
        return self._ledger_transaction.run(reduce, write=True)

    def get_admitted_completion(self, *, delegation_id: DelegationId) -> PendingCompletion | None:
        now = time.time()
        def reduce(state):
            row = find(state, delegation_id)
            if (row is None or row['delivery_state'] != 'delivered' or row['event_json'] is None
                    or row['delivery_attempts'] >= DELEGATION_MAX_DELIVERY_ATTEMPTS
                    or _past_replay_age(now, row['completed_at'], row['dispatched_at'])):
                return None
            return offer(row)
        return self._ledger_transaction.run(reduce, write=False)

    def delete_unscheduled_delegation(self, *, delegation_id: DelegationId) -> None:
        def reduce(state):
            rows(state)[:] = [r for r in rows(state) if r['delegation_id'] != delegation_id]
        self._ledger_transaction.run(reduce, write=True)

    def get_delegation(self, *, delegation_id: DelegationId) -> DelegationRecord | None:
        def reduce(state):
            row = find(state, delegation_id)
            if row is None:
                return None
            return DelegationRecord(delegation_id=delegation_id, origin_session=row['origin_session'], state=row['state'],
                dispatched_at=row['dispatched_at'], completed_at=row['completed_at'],
                result=json.loads(row['result_json']) if row['result_json'] else None,
                delivery_state=DeliveryState(row['delivery_state']), delivery_attempts=row['delivery_attempts'],
                origin_session_id=row['origin_session_id'] or '')
        return self._ledger_transaction.run(reduce, write=False)

    def list_finished_delegations(self, *, origin_ui_session_id: str = '', parent_session_id: str = '',
            limit: int = 20, now: float | None = None) -> tuple[FinishedDelegationRow, ...]:
        selectors = [(k, v) for k, v in (('origin_ui_session_id', origin_ui_session_id), ('parent_session_id', parent_session_id)) if v]
        if not selectors:
            return ()
        cutoff = (time.time() if now is None else now)-DELEGATION_FAILURE_WINDOW_SECONDS
        def reduce(state):
            selected = sorted((r for r in rows(state) if r['state'] != 'running' and r['completed_at'] is not None
                and r['completed_at'] >= cutoff and any(r[k] == v for k, v in selectors)), key=lambda r: r['completed_at'], reverse=True)
            return tuple(FinishedDelegationRow(delegation_id=DelegationId(r['delegation_id']), state=r['state'],
                dispatched_at=r['dispatched_at'], completed_at=r['completed_at'], task=_json_object(r['task_json']),
                result=_json_object(r['result_json'])) for r in (selected if limit < 0 else selected[:limit]))
        return self._ledger_transaction.run(reduce, write=False)

    def list_inflight_delegations(self) -> tuple[InflightDelegation, ...]:
        return self._ledger_transaction.run(lambda s: tuple(InflightDelegation(delegation_id=DelegationId(r['delegation_id']),
            origin_session=r['origin_session'], origin_ui_session_id=r['origin_ui_session_id'], parent_session_id=r['parent_session_id'],
            dispatched_at=r['dispatched_at'], owner_pid=r['owner_pid'], owner_started_at=r['owner_started_at'],
            task=json.loads(r['task_json'] or '{}'), origin_session_id=r['origin_session_id'] or '',
            result=json.loads(r['result_json']) if r['result_json'] else None, state=r['state'], updated_at=r['updated_at'])
            for r in rows(s) if r['state'] == 'running'), write=False)
