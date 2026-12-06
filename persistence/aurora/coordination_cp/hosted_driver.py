"""Typed driver state machine; original fact + evidence atomic placement CAS.

Transition specifications are private fixed field contracts, never SQL ingress.
Host liveness and remote execution remain outside these side-effect-free reducers.
"""
from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Collection, Mapping
from typing import Any, Callable

from ...core.identity import JsonValue
from ...gateway.hosted_rooms import (
    SHOWN_TASK_STATUSES, TERMINAL_STATUSES, DriverLease, HostedPlacement, HostedTaskIdentity,
    InvalidTaskTransitionError, LeaseHeldError, LeaseRelease, RoomChangeRows, RoomRecovery,
    RoomUnavailableError, StaleLeaseError, StaleTaskError, TaskAttempt, TaskConflictError, TaskStatus, TerminalStatus,
)
from session_rules.hosted_rooms import clock, compact_json
from session_rules.hosted_tasks import (
    MAX_RETAINED_TERMINAL_TASKS, MAX_TASK_PRUNE_BATCH, TERMINAL_TASK_RETENTION_SECONDS, normalize_task_payload,
)
from .hosted_graph import HostedPlacementTransaction
from .hosted_rows import find
from .hosted_work import capture_transition
from .hosted_driver_transitions import DriverTransitions, Transition, GENERATION_TRANSITIONS, GENERATION_STALE
from .hosted_driver_rows import (
    Row, Replay, _TASK_COLUMN_ORDER, _cancel_replay, _generations_match, _lease_from_row, _lease_row_matches,
    _require_cancel_generation, _run_fence, _settlement, _task_from_row, _task_identity_from_row,
    load_task, require_active_lease, require_room_authority, tasks_in_order,
)




class CPHostedRoomDriver(DriverTransitions):
    def __init__(self, profile: HostedPlacementTransaction, shared: HostedPlacementTransaction) -> None:
        self._placements = {'profile': profile, 'shared': shared}

    def _run(self, placement: HostedPlacement, reducer: Any, *, write: bool) -> Any:
        if placement not in self._placements:
            raise ValueError('unknown hosted placement')
        return self._placements[placement].run(lambda state: reducer(state.hosted), write=write)

    def _transition(self, placement: HostedPlacement, identity: HostedTaskIdentity, *, transition: Transition,
                    set_params: tuple[Any, ...], fence_params: tuple[Any, ...], stale: str, now: float,
                    lease: DriverLease | None = None, lease_first: bool = True, replay: Replay | None = None,
                    guard: Callable[[Row], None] | None = None, allow_expired_lease: bool = False) -> dict[str, Any]:
        def reduce(rows):
            if lease is not None and lease_first:
                require_active_lease(rows, lease, now=now)
            row = load_task(rows, identity)
            if replay is not None and (replayed := replay(row)) is not None:
                return replayed
            if lease is not None and not lease_first:
                require_active_lease(rows, lease, now=now, allow_expired=allow_expired_lease)
            if guard is not None:
                guard(row)
            if (row['status'] not in transition.statuses
                    or tuple(row[k] for k in transition.fences) != fence_params):
                raise StaleTaskError(stale)
            if len(transition.fields) != len(set_params):
                raise AssertionError('invalid fixed driver transition arity')
            row.update(transition.fixed)
            row.update(zip(transition.fields, set_params))
            capture_transition(rows, identity.room_id)
            return _task_from_row(load_task(rows, identity))
        return self._run(placement, reduce, write=True)

    def _generation_transition(self, placement: HostedPlacement, identity: HostedTaskIdentity, lease: DriverLease,
                               name: str, execution_generation: int, cancel_generation: int, *, now: float,
                               set_params: tuple[Any, ...], replay: Replay | None = None) -> dict[str, Any]:
        transition = GENERATION_TRANSITIONS[name]
        generation_stale, stale = GENERATION_STALE[name]
        def guard(row):
            if not _generations_match(row, transition.statuses[0], execution_generation, cancel_generation):
                raise StaleTaskError(generation_stale)
        return self._transition(placement, identity, lease=lease, now=now, replay=replay, guard=guard,
            transition=transition, set_params=set_params, fence_params=(execution_generation, cancel_generation), stale=stale)

    def _run_fence_transition(self, placement: HostedPlacement, attempt: TaskAttempt, *, guard_stale: str,
                              lease_generation: Callable[[Any], int] = int, **transition: Any) -> dict[str, Any]:
        lease = attempt.lease
        def guard(row):
            if not _generations_match(row, 'running', attempt.execution_generation, attempt.cancel_generation) or (
                row['run_gateway_id'], row['run_process_generation'], lease_generation(row['run_lease_generation'])
            ) != _run_fence(lease):
                raise StaleTaskError(guard_stale)
        return self._transition(placement, attempt.identity, lease=lease, guard=guard,
            fence_params=(attempt.execution_generation, attempt.cancel_generation, *_run_fence(lease)), **transition)

    def acquire_lease(self, *, placement: HostedPlacement, room_id: str, gateway_id: str, authority_epoch: int,
                      process_generation: str, ttl_seconds: float, now: float | None = None) -> DriverLease:
        timestamp = clock(now)
        expires = timestamp + float(ttl_seconds)
        def reduce(rows):
            require_room_authority(rows, room_id, gateway_id, authority_epoch)
            row = find(rows['hosted_room_driver_leases'], room_id=room_id)
            if row is None:
                row = dict(room_id=room_id, gateway_id=gateway_id, authority_epoch=authority_epoch,
                           process_generation=process_generation, lease_generation=1, expires_at=expires,
                           acquired_at=timestamp, updated_at=timestamp, released_at=None)
                rows['hosted_room_driver_leases'].append(row)
                return _lease_from_row(row)
            same_authority = row['gateway_id'] == gateway_id and int(row['authority_epoch']) == authority_epoch
            live = row['released_at'] is None and float(row['expires_at']) > timestamp
            if same_authority and row['process_generation'] == process_generation and live:
                row.update(expires_at=max(float(row['expires_at']), expires), updated_at=timestamp)
                return _lease_from_row(row)
            if same_authority and live:
                raise LeaseHeldError('room driver lease is held by another generation')
            row.update(gateway_id=gateway_id, authority_epoch=authority_epoch, process_generation=process_generation,
                       lease_generation=int(row['lease_generation'])+1, expires_at=expires, acquired_at=timestamp,
                       updated_at=timestamp, released_at=None)
            return _lease_from_row(row, reclaimed=True)
        return self._run(placement, reduce, write=True)

    def renew_lease(self, lease: DriverLease, *, placement: HostedPlacement, ttl_seconds: float,
                    now: float | None = None) -> DriverLease:
        timestamp = clock(now)
        requested = timestamp + float(ttl_seconds)
        def reduce(rows):
            row = require_active_lease(rows, lease, now=timestamp)
            expires = max(float(row['expires_at']), requested)
            row.update(expires_at=expires, updated_at=timestamp)
            return dataclasses.replace(lease, expires_at=expires, reclaimed=False)
        return self._run(placement, reduce, write=True)

    def release_lease(self, lease: DriverLease, *, placement: HostedPlacement, now: float | None = None) -> LeaseRelease:
        timestamp = clock(now)
        def reduce(rows):
            require_room_authority(rows, lease.room_id, lease.gateway_id, lease.authority_epoch)
            row = find(rows['hosted_room_driver_leases'], room_id=lease.room_id)
            if not _lease_row_matches(row, lease):
                raise StaleLeaseError('driver lease is stale')
            if row['released_at'] is not None:
                return LeaseRelease(lease=_lease_from_row(row), idempotent=True)
            if float(row['expires_at']) <= timestamp:
                raise StaleLeaseError('driver lease expired before release')
            if any(r['room_id'] == lease.room_id and r['status'] == 'running' for r in rows['hosted_room_driver_tasks']):
                raise InvalidTaskTransitionError('cannot release a room lease while tasks are running')
            row.update(expires_at=timestamp, updated_at=timestamp, released_at=timestamp)
            return LeaseRelease(lease=_lease_from_row(row), idempotent=False)
        return self._run(placement, reduce, write=True)

    def admit_task(self, identity: HostedTaskIdentity, *, placement: HostedPlacement, payload: Mapping[str, JsonValue],
                   now: float | None = None) -> Mapping[str, JsonValue]:
        normalized, encoded, digest = normalize_task_payload(dict(payload))
        timestamp = clock(now)
        def reduce(rows):
            room = find(rows['hosted_rooms'], room_id=identity.room_id)
            if room is None or room['disbanded_at'] is not None:
                raise RoomUnavailableError('hosted room does not exist' if room is None else 'hosted room is disbanded')
            existing = load_task(rows, identity, required=False)
            if existing is not None:
                if existing['payload_digest'] != digest or existing['payload_json'] != encoded:
                    raise TaskConflictError('task_id is already bound to a different payload')
                return _task_from_row(existing, idempotent=True)
            if find(rows['hosted_room_driver_tasks'], room_id=identity.room_id, thread_id=identity.thread_id, turn_id=identity.turn_id) is not None:
                raise TaskConflictError('thread_id and turn_id are already bound to a task')
            task = dict.fromkeys(_TASK_COLUMN_ORDER)
            task.update(dataclasses.asdict(identity))
            task.update(source_event_seq=normalized['source_event_seq'], payload_json=encoded, payload_digest=digest,
                        status='queued', execution_generation=0, cancel_generation=0, created_at=timestamp, updated_at=timestamp)
            rows['hosted_room_driver_tasks'].append(task)
            capture_transition(rows, identity.room_id)
            return _task_from_row(load_task(rows, identity))
        return self._run(placement, reduce, write=True)

    def start_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                   expected_cancel_generation: int, now: float | None = None) -> TaskAttempt:
        timestamp = clock(now)
        def reduce(rows):
            require_active_lease(rows, lease, now=timestamp)
            row = load_task(rows, identity)
            _require_cancel_generation(row, expected_cancel_generation)
            if row['status'] != 'queued':
                raise InvalidTaskTransitionError(f"cannot start task in state '{row['status']}'")
            ordered = tasks_in_order(rows, identity.room_id)
            if any(r['status'] in ('running', 'indeterminate', 'stopping') for r in ordered):
                raise InvalidTaskTransitionError('room recovery must resolve the prior task before starting new work')
            next_queued = next((r for r in ordered if r['status'] == 'queued'), None)
            if next_queued is None or next_queued['task_id'] != identity.task_id:
                raise InvalidTaskTransitionError('task is not next in the hosted room event order')
            generation = int(row['execution_generation'])+1
            row.update(status='running', execution_generation=generation, run_gateway_id=lease.gateway_id,
                       run_process_generation=lease.process_generation, run_lease_generation=lease.lease_generation,
                       started_at=timestamp, updated_at=timestamp)
            capture_transition(rows, identity.room_id)
            return TaskAttempt(identity=identity, lease=lease, execution_generation=generation, cancel_generation=expected_cancel_generation)
        return self._run(placement, reduce, write=True)
    def mark_attempt_indeterminate(self, attempt: TaskAttempt, lease: DriverLease, *, placement: HostedPlacement,
                                   now: float | None = None) -> None:
        timestamp = clock(now)
        def reduce(rows):
            require_active_lease(rows, lease, now=timestamp)
            row = load_task(rows, attempt.identity)
            if not _generations_match(row, 'running', attempt.execution_generation, attempt.cancel_generation):
                return
            row.update(status='indeterminate', indeterminate_at=timestamp, updated_at=timestamp)
            capture_transition(rows, lease.room_id)
        self._run(placement, reduce, write=True)

    def recover_room(self, lease: DriverLease, *, placement: HostedPlacement, now: float | None = None) -> RoomRecovery:
        timestamp = clock(now)
        def reduce(rows):
            require_active_lease(rows, lease, now=timestamp)
            for row in tasks_in_order(rows, lease.room_id, 'running'):
                # SQL NOT(AND) is UNKNOWN, not true, if every comparable term
                # matches and one run term is NULL. Preserve that legacy cut.
                run = tuple(row[k] for k in ('run_gateway_id', 'run_process_generation', 'run_lease_generation'))
                if any(actual is not None and actual != expected for actual, expected in zip(run, _run_fence(lease))):
                    row.update(status='indeterminate', indeterminate_at=timestamp, updated_at=timestamp)
            capture_transition(rows, lease.room_id)
            return RoomRecovery(**{status: tuple(_task_identity_from_row(row) for row in tasks_in_order(rows, lease.room_id, status))
                                   for status in ('queued', 'indeterminate')})
        return self._run(placement, reduce, write=True)

    def prune_published_terminal_tasks(self, *, placement: HostedPlacement, room_id: str, now: float | None = None,
                                       retention_seconds: float = TERMINAL_TASK_RETENTION_SECONDS,
                                       retain: int = MAX_RETAINED_TERMINAL_TASKS) -> int:
        timestamp = clock(now)
        def reduce(rows):
            publications = {r['task_id'] for r in rows['hosted_room_policy_publications'] if r['room_id'] == room_id
                            and r['kind'] in ('turn.settled', 'turn.failed', 'turn.cancelled')}
            terminal = sorted((r for r in rows['hosted_room_driver_tasks'] if r['room_id'] == room_id
                and r['status'] in ('settled', 'failed', 'cancelled') and r['task_id'] in publications),
                key=lambda r: (r['terminal_at'] is None, -(r['terminal_at'] or 0), r['task_id']))
            candidates = {str(r['task_id']) for i, r in enumerate(terminal)
                if i >= retain or (r['terminal_at'] is not None and float(r['terminal_at']) <= timestamp-float(retention_seconds))}
            # Keep the original ordered batch, not arbitrary set iteration.
            selected = [r for r in terminal if str(r['task_id']) in candidates][:MAX_TASK_PRUNE_BATCH]
            ids = {r['task_id'] for r in selected}
            rows['hosted_room_driver_tasks'][:] = [r for r in rows['hosted_room_driver_tasks']
                                                 if not (r['room_id'] == room_id and r['task_id'] in ids)]
            return len(selected)
        return self._run(placement, reduce, write=True)

    def get_task(self, identity: HostedTaskIdentity, *, placement: HostedPlacement) -> Mapping[str, JsonValue]:
        return self._run(placement, lambda rows: _task_from_row(load_task(rows, identity)), write=False)

    def list_tasks(self, *, placement: HostedPlacement, room_id: str,
                   status: TaskStatus | None = None) -> tuple[Mapping[str, JsonValue], ...]:
        return self._run(placement, lambda rows: tuple(_task_from_row(r) for r in tasks_in_order(rows, room_id, status)), write=False)

    def room_task_summary(self, *, placement: HostedPlacement, room_id: str,
                          statuses: Collection[str]) -> tuple[Mapping[str, int], tuple[Mapping[str, JsonValue], ...]]:
        statuses = tuple(statuses)
        def reduce(rows):
            tasks = tasks_in_order(rows, room_id)
            counts = Counter(r['status'] for r in tasks)
            return dict(sorted(counts.items())), tuple(_task_from_row(r) for r in tasks if r['status'] in statuses)
        return self._run(placement, reduce, write=False)

    def room_change_rows(self, *, placement: HostedPlacement,
                         statuses: Collection[str] = SHOWN_TASK_STATUSES) -> Mapping[str, RoomChangeRows]:
        statuses = tuple(statuses)
        def reduce(rows):
            return {room['room_id']: RoomChangeRows(room['next_seq'], room['revision'], tuple(sorted(
                (r['task_id'], r['status'], r['execution_generation'], r['cancel_generation'])
                for r in rows['hosted_room_driver_tasks'] if r['room_id'] == room['room_id'] and r['status'] in statuses)))
                for room in rows['hosted_rooms'] if room['disbanded_at'] is None}
        return self._run(placement, reduce, write=False)

    def get_task_for_turn(self, identity: HostedTaskIdentity, *,
                          placement: HostedPlacement) -> Mapping[str, JsonValue] | None:
        def reduce(rows):
            row = find(rows['hosted_room_driver_tasks'], room_id=identity.room_id, thread_id=identity.thread_id, turn_id=identity.turn_id)
            return _task_from_row(row) if row is not None else None
        return self._run(placement, reduce, write=False)
