"""Fixed typed driver transitions and public recovery/cancel wrappers."""
from __future__ import annotations
from dataclasses import dataclass
from collections.abc import Mapping
from typing import Any
from ...core.identity import JsonValue
from ...gateway.hosted_rooms import (
    TERMINAL_STATUSES, DriverLease, HostedPlacement, HostedTaskIdentity, InvalidTaskTransitionError,
    StaleTaskError, TaskAttempt, TerminalStatus,
)
from session_rules.hosted_rooms import clock, compact_json
from .hosted_driver_rows import Row, _cancel_replay, _generations_match, _require_cancel_generation, _settlement, _task_from_row

@dataclass(frozen=True)
class Transition:
    statuses: tuple[str, ...]
    fields: tuple[str, ...]
    fixed: tuple[tuple[str, Any], ...] = ()
    fences: tuple[str, ...] = ('execution_generation', 'cancel_generation')


SETTLEMENT = ('status', 'settlement_id', 'settlement_status', 'result_json', 'terminal_at', 'updated_at')
REQUEUED = (('status', 'queued'), ('run_gateway_id', None), ('run_process_generation', None), ('run_lease_generation', None))
CANCEL = ('cancel_generation', 'cancel_id', 'terminal_at', 'updated_at')
RUN_FENCE = ('run_gateway_id', 'run_process_generation', 'run_lease_generation')
SETTLE_RUNNING = Transition(('running',), SETTLEMENT, fences=('execution_generation', 'cancel_generation', *RUN_FENCE))
SETTLE_STOPPING = Transition(('stopping',), SETTLEMENT)
REQUEUE_RUNNING = Transition(('running',), ('updated_at',), (*REQUEUED, ('started_at', None)),
                             ('execution_generation', 'cancel_generation', *RUN_FENCE))
CANCEL_QUEUED = Transition(('queued', 'deferred'), CANCEL, (('status', 'cancelled'),), ('cancel_generation',))
BEGIN_STOP = Transition(('running', 'indeterminate'), ('cancel_generation', 'cancel_id', 'updated_at'),
                        (('status', 'stopping'),), ('cancel_generation',))
COMPLETE_STOP = Transition(('stopping',), ('terminal_at', 'updated_at'), (('status', 'cancelled'),), ('cancel_id', 'cancel_generation'))
GENERATION_TRANSITIONS = {
    'resolve': Transition(('indeterminate',), SETTLEMENT),
    'resolve_cancel': Transition(('indeterminate',), CANCEL, (('status', 'cancelled'),)),
    'requeue': Transition(('indeterminate',), ('updated_at',), (*REQUEUED, ('started_at', None), ('indeterminate_at', None))),
    'defer': Transition(('indeterminate',), ('result_json', 'terminal_at', 'updated_at'), (('status', 'deferred'),)),
    'defer_stopping': Transition(('stopping',), ('result_json', 'terminal_at', 'updated_at'), (('status', 'deferred'),)),
    'reopen_deferred': Transition(('deferred',), ('started_at', 'indeterminate_at', 'updated_at'),
                                  (('status', 'indeterminate'), ('result_json', None), ('terminal_at', None))),
    'requeue_deferred': Transition(('deferred',), ('updated_at',), (*REQUEUED, ('result_json', None),
                                   ('started_at', None), ('terminal_at', None), ('indeterminate_at', None))),
}
GENERATION_STALE = {
    'resolve': ('indeterminate task generation changed', 'indeterminate task changed during reconciliation'),
    'resolve_cancel': ('indeterminate cancellation proof is stale', 'indeterminate cancellation proof lost its fence'),
    'requeue': ('indeterminate task generation changed', 'indeterminate task changed during requeue'),
    'defer': ('indeterminate task generation changed', 'indeterminate task changed during deferral'),
    'defer_stopping': ('stopping task generation changed', 'stopping task changed during deferral'),
    'reopen_deferred': ('deferred task generation changed', 'deferred task changed during reopen'),
    'requeue_deferred': ('deferred task generation changed', 'deferred task changed during requeue'),
}



class DriverTransitions:
    def settle_task(self, attempt: TaskAttempt, *, placement: HostedPlacement, settlement_id: str,
                        status: TerminalStatus, result: JsonValue, now: float | None = None,
                        allow_expired_lease: bool = False) -> Mapping[str, JsonValue]:
            now = clock(now)
            replay, set_params = _settlement(settlement_id, status, result, now)
            return self._run_fence_transition(
                placement, attempt, guard_stale="task attempt is stale or cancelled", lease_first=False, now=now,
                replay=replay, transition=SETTLE_RUNNING, set_params=set_params, stale="task changed during settlement",
                allow_expired_lease=allow_expired_lease)

    def settle_stopping_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                 expected_execution_generation: int, expected_cancel_generation: int, settlement_id: str,
                                 status: TerminalStatus, result: JsonValue, now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            replay, set_params = _settlement(settlement_id, status, result, now)
            return self._transition(
                placement, identity, lease=lease, lease_first=False, now=now, replay=replay, transition=SETTLE_STOPPING,
                set_params=set_params, fence_params=(expected_execution_generation, expected_cancel_generation),
                stale="task completion lost the stop race")

    def resolve_indeterminate_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                       expected_execution_generation: int, expected_cancel_generation: int,
                                       settlement_id: str, status: TerminalStatus, result: JsonValue,
                                       now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            replay, set_params = _settlement(settlement_id, status, result, now)
            return self._generation_transition(
                placement, identity, lease, "resolve", expected_execution_generation, expected_cancel_generation, now=now,
                replay=replay, set_params=set_params)

    def resolve_indeterminate_cancellation(self, identity: HostedTaskIdentity, lease: DriverLease, *,
                                               placement: HostedPlacement, expected_execution_generation: int,
                                               expected_cancel_generation: int, cancel_id: str,
                                               now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            return self._generation_transition(
                placement, identity, lease, "resolve_cancel", expected_execution_generation, expected_cancel_generation,
                now=now, replay=_cancel_replay(cancel_id), set_params=(expected_cancel_generation + 1, cancel_id, now, now))

    def requeue_indeterminate_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                       expected_execution_generation: int, expected_cancel_generation: int,
                                       now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            return self._generation_transition(
                placement, identity, lease, "requeue", expected_execution_generation, expected_cancel_generation, now=now,
                set_params=(now,))

    def defer_indeterminate_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                     expected_execution_generation: int, expected_cancel_generation: int, reason: str,
                                     now: float | None = None) -> Mapping[str, JsonValue]:
            return self._defer(placement, identity, lease, "defer", expected_execution_generation,
                               expected_cancel_generation, reason=reason, now=now)

    def defer_unconfirmed_stop(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                   expected_execution_generation: int, expected_cancel_generation: int, reason: str,
                                   now: float | None = None) -> Mapping[str, JsonValue]:
            return self._defer(placement, identity, lease, "defer_stopping", expected_execution_generation,
                               expected_cancel_generation, reason=reason, now=now)

    def _defer(self, placement: HostedPlacement, identity: HostedTaskIdentity, lease: DriverLease, name: str,
                   expected_execution_generation: int, expected_cancel_generation: int, *, reason: str,
                   now: float | None) -> dict[str, Any]:
            result_json = compact_json({"reason": reason, "retryable": True})
            now = clock(now)

            def replay(row: Row) -> dict[str, Any] | None:
                deferred = _generations_match(row, "deferred", expected_execution_generation, expected_cancel_generation)
                return _task_from_row(row, idempotent=True) if deferred and row["result_json"] == result_json else None
            return self._generation_transition(
                placement, identity, lease, name, expected_execution_generation, expected_cancel_generation, now=now,
                replay=replay, set_params=(result_json, now, now))

    def requeue_deferred_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                  expected_execution_generation: int, expected_cancel_generation: int,
                                  now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            return self._generation_transition(
                placement, identity, lease, "requeue_deferred", expected_execution_generation, expected_cancel_generation,
                now=now, set_params=(now,))

    def reopen_deferred_task(self, identity: HostedTaskIdentity, lease: DriverLease, *, placement: HostedPlacement,
                                 expected_execution_generation: int, expected_cancel_generation: int,
                                 now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)
            return self._generation_transition(
                placement, identity, lease, "reopen_deferred", expected_execution_generation, expected_cancel_generation,
                now=now, set_params=(now, now, now))

    def requeue_not_admitted_task(self, attempt: TaskAttempt, *, placement: HostedPlacement,
                                      now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)

            def replay(row: Row) -> dict[str, Any] | None:
                requeued = _generations_match(row, "queued", attempt.execution_generation, attempt.cancel_generation) and (
                    row["run_gateway_id"], row["run_process_generation"], row["run_lease_generation"]) == (None, None, None)
                return _task_from_row(row, idempotent=True) if requeued else None
            return self._run_fence_transition(
                placement, attempt, guard_stale="not-admitted task attempt lost its fence",
                lease_generation=lambda value: int(value or 0), now=now, replay=replay, transition=REQUEUE_RUNNING,
                set_params=(now,), stale="not-admitted task changed during requeue")

    def cancel_task(self, identity: HostedTaskIdentity, *, placement: HostedPlacement, cancel_id: str,
                        expected_cancel_generation: int, now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)

            def guard(row: Row) -> None:
                if row["status"] in TERMINAL_STATUSES:
                    raise InvalidTaskTransitionError(f"cannot cancel task in state '{row['status']}'")
                if row["status"] not in {"queued", "deferred"}:
                    raise InvalidTaskTransitionError("running work requires acknowledged two-phase cancellation")
                _require_cancel_generation(row, expected_cancel_generation)
            return self._transition(
                placement, identity, now=now, replay=_cancel_replay(cancel_id), guard=guard, transition=CANCEL_QUEUED,
                set_params=(expected_cancel_generation + 1, cancel_id, now, now), fence_params=(expected_cancel_generation,),
                stale="task changed during cancellation")

    def begin_task_cancel(self, identity: HostedTaskIdentity, *, placement: HostedPlacement, cancel_id: str,
                              expected_cancel_generation: int, now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)

            def guard(row: Row) -> None:
                if row["status"] in TERMINAL_STATUSES or row["status"] == "queued":
                    raise InvalidTaskTransitionError(f"cannot request remote stop in state '{row['status']}'")
                _require_cancel_generation(row, expected_cancel_generation)
            return self._transition(
                placement, identity, now=now, replay=_cancel_replay(cancel_id, "stopping"), guard=guard, transition=BEGIN_STOP,
                set_params=(expected_cancel_generation + 1, cancel_id, now), fence_params=(expected_cancel_generation,),
                stale="task changed during stop request")

    def complete_task_cancel(self, identity: HostedTaskIdentity, *, placement: HostedPlacement, cancel_id: str,
                                 expected_cancel_generation: int, now: float | None = None) -> Mapping[str, JsonValue]:
            now = clock(now)

            def guard(row: Row) -> None:
                if (row["status"], row["cancel_id"], int(row["cancel_generation"])) != (
                    "stopping", cancel_id, expected_cancel_generation):
                    raise StaleTaskError("task stop acknowledgement is stale")
            return self._transition(
                placement, identity, now=now, replay=_cancel_replay(cancel_id), guard=guard, transition=COMPLETE_STOP,
                set_params=(now, now), fence_params=(cancel_id, expected_cancel_generation),
                stale="task changed during stop acknowledgement")
