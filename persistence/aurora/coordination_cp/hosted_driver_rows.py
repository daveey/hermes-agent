"""Pure driver views and fences; no storage adapter or SQL evaluation."""
from __future__ import annotations
import json
from typing import Any, Callable
from ...core.identity import JsonValue
from ...gateway.hosted_rooms import (
    DriverLease, DriverValidationError, HostedTaskIdentity, TaskConflictError, StaleTaskError,
    RoomUnavailableError, StaleLeaseError,
)
from session_rules.hosted_tasks import normalize_task_payload
from session_rules.hosted_rooms import compact_json
from .hosted_rows import find
Row = dict[str, Any]
Replay = Callable[[Row], "dict[str, Any] | None"]


_TASK_COLUMN_ORDER = (
    "room_id", "task_id", "thread_id", "turn_id", "source_event_seq", "payload_json", "payload_digest", "status",
    "execution_generation", "cancel_generation", "run_gateway_id", "run_process_generation", "run_lease_generation",
    "cancel_id", "settlement_id", "settlement_status", "result_json", "created_at", "updated_at", "started_at",
    "terminal_at", "indeterminate_at")


def _lease_from_row(row: Row | dict[str, Any], *, reclaimed: bool = False) -> DriverLease:
    return DriverLease(
        room_id=row["room_id"], gateway_id=row["gateway_id"], authority_epoch=int(row["authority_epoch"]),
        process_generation=row["process_generation"], lease_generation=int(row["lease_generation"]),
        expires_at=float(row["expires_at"]), reclaimed=reclaimed)


def _task_identity_from_row(row: Row) -> HostedTaskIdentity:
    return HostedTaskIdentity(
        room_id=row["room_id"], task_id=row["task_id"], thread_id=row["thread_id"], turn_id=row["turn_id"])


def _optional(cast: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda value: cast(value) if value is not None else None


_TASK_VIEW_CASTS: dict[str, Callable[[Any], Any]] = {
    "execution_generation": int, "cancel_generation": int, "run_lease_generation": _optional(int),
    "result_json": _optional(json.loads), "created_at": float, "updated_at": float, "started_at": _optional(float),
    "terminal_at": _optional(float), "indeterminate_at": _optional(float)}


def _task_from_row(row: Row, *, idempotent: bool = False) -> dict[str, Any]:
    """The task view of one stored row; a stored payload that fails its normalization or integrity check refuses
    ``TaskConflictError``."""
    try:
        payload, encoded_payload, payload_digest = normalize_task_payload(json.loads(row["payload_json"]))
    except (TypeError, json.JSONDecodeError, DriverValidationError) as exc:
        raise TaskConflictError("stored task payload is invalid") from exc
    if (encoded_payload, payload_digest, payload["source_event_seq"]) != (
        row["payload_json"], row["payload_digest"], int(row["source_event_seq"])):
        raise TaskConflictError("stored task payload failed its integrity check")
    task: dict[str, Any] = {"identity": _task_identity_from_row(row), "payload": payload}
    for column in _TASK_COLUMN_ORDER[_TASK_COLUMN_ORDER.index("payload_digest"):]:
        task["result" if column == "result_json" else column] = _TASK_VIEW_CASTS.get(column, lambda v: v)(row[column])
    task["idempotent"] = idempotent
    return task


def _run_fence(lease: DriverLease) -> tuple[str, str, int]:
    """The ``_RUN_FENCE`` bind order: (gateway_id, process_generation, lease_generation)."""
    return lease.gateway_id, lease.process_generation, lease.lease_generation


def _lease_row_matches(row: Row | None, lease: DriverLease) -> bool:
    return row is not None and (
        row["gateway_id"], int(row["authority_epoch"]), row["process_generation"], int(row["lease_generation"])
    ) == (lease.gateway_id, lease.authority_epoch, lease.process_generation, lease.lease_generation)


def _settlement(settlement_id: str, status: str, result: JsonValue, now: float) -> tuple[Replay, tuple[Any, ...]]:
    """(replay predicate, ``_SETTLE_SET`` params) of one settlement the caller has checked; the replay treats an
    identical committed settlement as idempotent and a different one as a conflict."""
    result_json = compact_json(result)

    def replay(row: Row) -> dict[str, Any] | None:
        if row["settlement_id"] is None:
            return None
        if (row["settlement_id"], row["settlement_status"], row["result_json"]) == (settlement_id, status, result_json):
            return _task_from_row(row, idempotent=True)
        raise TaskConflictError("task already has a different terminal settlement")
    return replay, (status, settlement_id, status, result_json, now, now)


def _cancel_replay(cancel_id: str, status: str = "cancelled") -> Replay:
    """Replay predicate: same cancel_id already committed in ``status``."""
    return lambda row: (
        _task_from_row(row, idempotent=True) if row["status"] == status and row["cancel_id"] == cancel_id else None)


def _generations_match(row: Row, status: str, execution_generation: int, cancel_generation: int) -> bool:
    return (row["status"], int(row["execution_generation"]), int(row["cancel_generation"])) == (
        status, execution_generation, cancel_generation)


def _require_cancel_generation(row: Row, expected_cancel_generation: int) -> None:
    if int(row["cancel_generation"]) != expected_cancel_generation:
        raise StaleTaskError("task cancellation generation changed")

def load_task(rows, identity, *, required=True):
    row = find(rows['hosted_room_driver_tasks'], room_id=identity.room_id, task_id=identity.task_id)
    if row is None:
        if required:
            raise TaskConflictError('task does not exist')
        return None
    if _task_identity_from_row(row) != identity:
        raise TaskConflictError('task_id is already bound to a different turn')
    return row


def tasks_in_order(rows, room_id, status=None):
    return sorted((r for r in rows['hosted_room_driver_tasks'] if r['room_id'] == room_id
                   and (status is None or r['status'] == status)),
                  key=lambda r: (r['source_event_seq'], r['created_at'], r['task_id']))


def require_room_authority(rows, room_id, gateway_id, epoch):
    room = find(rows['hosted_rooms'], room_id=room_id)
    if room is None or room['disbanded_at'] is not None:
        raise RoomUnavailableError('hosted room does not exist' if room is None else 'hosted room is disbanded')
    if room['authority_gateway_id'] != gateway_id or int(room['authority_epoch']) != epoch:
        raise StaleLeaseError('hosted room authority changed')
    return room


def require_active_lease(rows, lease, *, now, allow_expired=False):
    require_room_authority(rows, lease.room_id, lease.gateway_id, lease.authority_epoch)
    row = find(rows['hosted_room_driver_leases'], room_id=lease.room_id)
    if not _lease_row_matches(row, lease) or row['released_at'] is not None or (not allow_expired and float(row['expires_at']) <= now):
        raise StaleLeaseError('driver lease is stale or expired')
    return row
