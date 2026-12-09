"""Host-local ``WorkerExecutionRepository`` on ``aurora-coordination.db``.

Stores worker executions (``worker_executions`` — strictly NO ``REFERENCES sessions(id)``) and
strict receipt streams (``worker_receipts``) in ``aurora-coordination.db``. Host-local worker
verbs (registration, adoption, claim verification, child reservation, finish, turn/compression
leases and delegation ledger operations) run directly on ``aurora-coordination.db``; session- and
transcript-table-only worker verbs explicitly raise ``CapabilityUnsupported`` via
``UnsupportedRepository``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from process_identity import holder_process_is_dead
from session_rules.session_ids import new_session_id

from persistence.authority.coordination import COMPLETION_DELIVERIES, DELEGATION_COMPLETION_STATUSES, DELEGATION_EVENT_KEYS, DELEGATION_MAX_DELIVERY_ATTEMPTS, DELEGATION_ROUTE_KEYS, DELEGATION_TASK_KEYS
from persistence.authority.vocabulary import admission_fingerprint
from persistence.core.canonical import canonical_json
from persistence.core.errors import AuthorityRefusal
from persistence.core.fences import AuthorityEpoch, ExecutionGeneration
from persistence.core.identity import JsonValue, SessionId
from tests._fixtures.persistence_sqlite.authority.coordination import _claim_lease_row
from tests._fixtures.persistence_sqlite.workers._runtime_workers import RETIRED_RECEIPT, descendant_range, retired_receipt
from persistence.workers.delegations import WorkerDelegationChild, WorkerDelegationClaim, WorkerDelegationCompletion, WorkerDelegationDispatch, WorkerDelegationPayload, WorkerDelegationView, delegation_payload
from persistence.workers.executions import ChildExecution, ChildReservation, WorkerExecutionId, WorkerExecutionRecord, WorkerExecutionRepository, WorkerKind, WorkerStatus, WorkerTurnLease
from persistence.workers.vocabulary import CHILD_SEPARATOR, RECEIPT_PAYLOAD_MAX_BYTES
from persistence.aurora._base import UnsupportedRepository, refuse
from tests.persistence.aurora.legacy._coordination import _resolve_turn_lease_key, ensure_compression_locks_table, ensure_delegation_tables, ensure_turn_leases_table
from tests.persistence.aurora.legacy._local import LocalCoordination, ensure_runtime_epoch_table, table_exists

if TYPE_CHECKING:
    from tests.persistence.aurora.legacy._worker_graph_coordination import WorkerGraphCoordination


__all__ = ["AuroraWorkerExecutions", "ensure_worker_tables"]

_VALID_KINDS = frozenset({"cron", "child", "compute", "kanban"})
_ROUTE = DELEGATION_ROUTE_KEYS
_DELIVERY_UPDATES = {
    "ack": "delivery_state='delivered', delivered_at=:now",
    "drop": "delivery_state='dropped'",
    "defer": "delivery_attempts=MAX(0, delivery_attempts-1)",
}
_REMOTE_ONLY_OPS = frozenset({
    "session.title", "session.title_source", "session.next_title", "session.activity",
    "session.activity_clear", "session.billing_route", "session.api_content",
    "session.message_api_content", "session.user_content", "session.create", "session.end",
    "session.lifecycle", "session.prompt", "session.sidecars", "session.tools",
    "session.tail_role", "session.row_role", "transcript.append", "usage.main",
    "usage.auxiliary", "compression.cooldown.record", "compression.cooldown.restore",
    "compression.cooldown.clear", "compression.fallback", "compression.ineffective",
    "compression.recovery", "compression.watermark", "compression.reopen",
    "compression.boundary", "compression.context", "compression.lineage",
    "compression.history", "compression.archive", "compression.publish",
    "compression.append",
})


def ensure_worker_tables(conn: sqlite3.Connection) -> None:
    ensure_runtime_epoch_table(conn)
    ensure_turn_leases_table(conn)
    ensure_compression_locks_table(conn)
    ensure_delegation_tables(conn)
    # Strictly NO REFERENCES sessions(id)!
    conn.execute(
        """CREATE TABLE IF NOT EXISTS worker_executions (
            execution_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('cron','child','compute','kanban')),
            owner_epoch INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('registered','running','unknown','terminal')),
            adoption_digest TEXT NOT NULL,
            last_sequence INTEGER NOT NULL DEFAULT 0 CHECK (last_sequence >= 0)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS worker_receipts (
            execution_id TEXT NOT NULL REFERENCES worker_executions(execution_id) ON DELETE RESTRICT,
            sequence INTEGER NOT NULL CHECK (sequence > 0),
            payload_digest TEXT NOT NULL,
            result_json TEXT NOT NULL,
            PRIMARY KEY (execution_id, sequence)
        )"""
    )


def _text(value: Any, *, max_len: int = 1024) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise AuthorityRefusal("invalid_params")
    return value


def _secret_digest(secret: Any) -> str:
    return hashlib.sha256(_text(secret).encode("utf-8")).hexdigest()


def _encode_json(value: Any) -> str:
    try:
        return canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_params") from exc


def _record(row: sqlite3.Row) -> WorkerExecutionRecord:
    return WorkerExecutionRecord(
        execution_id=WorkerExecutionId(str(row["execution_id"])),
        session_id=SessionId(str(row["session_id"])),
        kind=WorkerKind(str(row["kind"])),
        owner_epoch=AuthorityEpoch(int(row["owner_epoch"])),
        generation=ExecutionGeneration(int(row["generation"])),
        status=WorkerStatus(str(row["status"])),
        last_sequence=int(row["last_sequence"]),
    )


def _assignment(conn: sqlite3.Connection, execution_id: str, session_id: str, generation: Any) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM worker_executions WHERE execution_id = ?", (execution_id,)).fetchone()
    if row is None:
        raise AuthorityRefusal("not_found")
    if str(row["session_id"]) != session_id:
        raise AuthorityRefusal("permission_denied")
    if type(generation) is not int or int(row["generation"]) != generation:
        raise AuthorityRefusal("stale_generation")
    return row


def _compact_receipts(conn: sqlite3.Connection, execution_id: str) -> None:
    conn.execute(
        "UPDATE worker_receipts SET result_json = ? WHERE execution_id = ? AND json_valid(result_json) "
        "AND (json_type(result_json, '$.messages') IS NOT NULL OR json_type(result_json, '$.session') IS NOT NULL)",
        (json.dumps(RETIRED_RECEIPT), execution_id),
    )


def _retire_descendants(conn: sqlite3.Connection, execution_id: str) -> None:
    lo, hi = descendant_range(execution_id)
    children = conn.execute(
        "SELECT execution_id FROM worker_executions WHERE execution_id >= ? AND execution_id < ? AND status != 'terminal'",
        (lo, hi),
    ).fetchall()
    for (child_eid,) in children:
        conn.execute("UPDATE worker_executions SET status = 'terminal' WHERE execution_id = ?", (child_eid,))
        _compact_receipts(conn, str(child_eid))


def _validate_lease_payload(payload: Any) -> tuple[str, float]:
    if not isinstance(payload, dict) or set(payload) != {"holder", "ttl_seconds"}:
        raise AuthorityRefusal("invalid_params")
    holder = _text(payload["holder"])
    ttl = payload["ttl_seconds"]
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or not 0.1 <= float(ttl) <= 3600.0:
        raise AuthorityRefusal("invalid_params")
    return holder, float(ttl)


def _op_turn(conn: sqlite3.Connection, session_id: str, payload: Any, operation: str) -> dict[str, Any]:
    holder, ttl = _validate_lease_payload(payload)
    key = _resolve_turn_lease_key(conn, session_id)
    now = time.time()
    if operation == "turn.acquire":
        value = _claim_lease_row(
            conn, "session_turn_leases", "conversation_id", key, holder, now, now + ttl,
            lambda h, e: float(e) <= now or holder_process_is_dead(h),
        )[0]
    else:
        value = (
            conn.execute(
                "UPDATE session_turn_leases SET expires_at = ? WHERE conversation_id = ? AND holder = ?",
                (now + ttl, key, holder),
            ).rowcount
            > 0
        )
    return {"value": bool(value)}


def _op_turn_cleanup(conn: sqlite3.Connection, session_id: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"target", "holder"}:
        raise AuthorityRefusal("invalid_params")
    target = _text(payload["target"])
    holder = _text(payload["holder"])
    key = _resolve_turn_lease_key(conn, session_id)
    if _resolve_turn_lease_key(conn, target) != key:
        raise AuthorityRefusal("permission_denied")
    conn.execute("DELETE FROM session_turn_leases WHERE conversation_id = ? AND holder = ?", (key, holder))
    return {"released": True}


def _op_compression_lock(conn: sqlite3.Connection, session_id: str, payload: Any, operation: str) -> dict[str, Any]:
    now = time.time()
    if operation == "compression.lock.holder":
        if payload:
            raise AuthorityRefusal("invalid_params")
        row = conn.execute(
            "SELECT holder FROM compression_locks WHERE session_id = ? AND expires_at >= ?",
            (session_id, now),
        ).fetchone()
        return {"value": None if row is None else str(row[0])}
    if operation == "compression.cleanup":
        if not isinstance(payload, dict) or set(payload) != {"target", "holder"}:
            raise AuthorityRefusal("invalid_params")
        target = _text(payload["target"])
        holder = _text(payload["holder"])
        if _resolve_turn_lease_key(conn, target) != _resolve_turn_lease_key(conn, session_id):
            raise AuthorityRefusal("permission_denied")
        conn.execute("DELETE FROM compression_locks WHERE session_id = ? AND holder = ?", (target, holder))
        return {"value": None}
    holder, ttl = _validate_lease_payload(payload)
    if operation == "compression.lock.acquire":
        value = _claim_lease_row(
            conn, "compression_locks", "session_id", session_id, holder, now, now + ttl,
            lambda h, e: float(e) < now or holder_process_is_dead(h),
        )[0]
    else:
        value = (
            conn.execute(
                "UPDATE compression_locks SET expires_at = ? WHERE session_id = ? AND holder = ?",
                (now + ttl, session_id, holder),
            ).rowcount
            > 0
        )
    return {"value": bool(value)}


def _op_finish(conn: sqlite3.Connection, session_id: str, payload: Any) -> dict[str, Any]:
    del conn, session_id
    if payload:
        raise AuthorityRefusal("invalid_params")
    return {"status": "terminal"}


def _shape(payload: Any, keys: set[str]) -> None:
    if not isinstance(payload, dict) or set(payload) != keys:
        raise AuthorityRefusal("invalid_params")


def _number(value: Any) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise AuthorityRefusal("invalid_params")


def _owned_delegation(conn: sqlite3.Connection, session_id: str, execution_id: str, delegation_id: Any) -> sqlite3.Row:
    did = _text(delegation_id, max_len=512)
    row = conn.execute("SELECT * FROM async_delegations WHERE delegation_id = ?", (did,)).fetchone()
    if row is None:
        raise AuthorityRefusal("not_found")
    if row["parent_session_id"] != session_id or row["owner_execution_id"] != execution_id:
        raise AuthorityRefusal("permission_denied")
    return row


class AuroraWorkerExecutions(UnsupportedRepository):
    """Worker SQL closures; local by default, or explicitly graph-coordinated."""

    _name = "worker_executions"
    _protocol = WorkerExecutionRepository

    def __init__(self, local: LocalCoordination | WorkerGraphCoordination) -> None:
        self._local = local

    def _apply_receipt(
        self,
        *,
        epoch: Any,
        execution_id: Any,
        session_id: Any,
        generation: Any,
        sequence: Any,
        operation: str,
        payload: Any,
        handlers: Mapping[str, Callable[[sqlite3.Connection, str, Any], dict[str, Any]]],
    ) -> dict[str, Any]:
        if type(sequence) is not int or sequence < 1 or not isinstance(operation, str):
            raise AuthorityRefusal("invalid_params")
        if operation not in handlers:
            if operation in _REMOTE_ONLY_OPS:
                refuse(f"{self._name}.{operation}")
            raise AuthorityRefusal("invalid_params")
        encoded = _encode_json(payload)
        if len(encoded.encode("utf-8", errors="surrogatepass")) > RECEIPT_PAYLOAD_MAX_BYTES:
            raise AuthorityRefusal("invalid_params")
        decoded_payload = json.loads(encoded)
        digest = admission_fingerprint(
            canonical_target=str(session_id),
            payload={"operation": operation, "payload": decoded_payload},
        )

        def _do(conn: sqlite3.Connection) -> dict[str, Any]:
            self._local.check_epoch(conn, epoch, write=True)
            row = _assignment(conn, str(execution_id), str(session_id), generation)
            if int(row["owner_epoch"]) != epoch:
                raise AuthorityRefusal("stale_epoch")
            old = conn.execute(
                "SELECT payload_digest, result_json FROM worker_receipts WHERE execution_id = ? AND sequence = ?",
                (execution_id, sequence),
            ).fetchone()
            if old is not None:
                if old["payload_digest"] != digest:
                    raise AuthorityRefusal("admission_conflict")
                if retired_receipt(old["result_json"]):
                    raise AuthorityRefusal("stale_generation")
                return json.loads(old["result_json"])
            if row["status"] not in ("registered", "running"):
                raise AuthorityRefusal("stale_generation")
            if sequence != int(row["last_sequence"]) + 1:
                raise AuthorityRefusal("invalid_params")
            result = handlers[operation](conn, str(session_id), decoded_payload)
            conn.execute(
                "INSERT INTO worker_receipts(execution_id, sequence, payload_digest, result_json) VALUES (?, ?, ?, ?)",
                (execution_id, sequence, digest, json.dumps(result, ensure_ascii=True, allow_nan=False)),
            )
            conn.execute(
                "UPDATE worker_executions SET last_sequence = ?, status = ? WHERE execution_id = ?",
                (sequence, "terminal" if operation == "execution.finish" else "running", execution_id),
            )
            if operation == "execution.finish":
                _compact_receipts(conn, str(execution_id))
                _retire_descendants(conn, str(execution_id))
            return result

        return self._local.write(_do, setup=ensure_worker_tables)

    def _local_handlers(self) -> dict[str, Callable[[sqlite3.Connection, str, Any], dict[str, Any]]]:
        return {
            "execution.finish": _op_finish,
            "turn.acquire": lambda conn, sid, p: _op_turn(conn, sid, p, "turn.acquire"),
            "turn.renew": lambda conn, sid, p: _op_turn(conn, sid, p, "turn.renew"),
            "turn.cleanup": _op_turn_cleanup,
            "compression.lock.acquire": lambda conn, sid, p: _op_compression_lock(conn, sid, p, "compression.lock.acquire"),
            "compression.lock.renew": lambda conn, sid, p: _op_compression_lock(conn, sid, p, "compression.lock.renew"),
            "compression.lock.holder": lambda conn, sid, p: _op_compression_lock(conn, sid, p, "compression.lock.holder"),
            "compression.cleanup": lambda conn, sid, p: _op_compression_lock(conn, sid, p, "compression.cleanup"),
        }

    # ── core WorkerExecutionRepository verbs ────────────────────────────────

    def register(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        kind: WorkerKind,
        adoption_secret: str,
        require_idle: bool = False,
    ) -> WorkerExecutionRecord:
        del require_idle
        eid = _text(execution_id)
        sid = _text(session_id)
        kind_val = getattr(kind, "value", kind)
        if kind_val not in _VALID_KINDS:
            raise AuthorityRefusal("invalid_params")
        digest = _secret_digest(adoption_secret)

        def _do(conn: sqlite3.Connection) -> WorkerExecutionRecord:
            self._local.check_epoch(conn, epoch, write=True)
            if type(generation) is not int or generation < 0:
                raise AuthorityRefusal("stale_generation")
            old = conn.execute("SELECT * FROM worker_executions WHERE execution_id = ?", (eid,)).fetchone()
            if old is not None:
                if (
                    old["session_id"], int(old["generation"]), old["kind"], int(old["owner_epoch"]), old["adoption_digest"],
                ) != (sid, generation, kind_val, epoch, digest):
                    raise AuthorityRefusal("admission_conflict")
                return _record(old)
            live = conn.execute(
                "SELECT 1 FROM worker_executions WHERE session_id = ? AND status != 'terminal' LIMIT 1",
                (sid,),
            ).fetchone()
            if live is not None:
                raise AuthorityRefusal("stale_generation")
            conn.execute(
                "INSERT INTO worker_executions(execution_id, session_id, kind, owner_epoch, generation, status, adoption_digest) "
                "VALUES (?, ?, ?, ?, ?, 'registered', ?)",
                (eid, sid, kind_val, epoch, generation, digest),
            )
            return _record(_assignment(conn, eid, sid, generation))

        return self._local.write(_do, setup=ensure_worker_tables)

    def adopt(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        adoption_secret: str,
    ) -> WorkerExecutionRecord:
        digest = _secret_digest(adoption_secret)

        def _do(conn: sqlite3.Connection) -> WorkerExecutionRecord:
            self._local.check_epoch(conn, epoch, write=True)
            row = _assignment(conn, str(execution_id), str(session_id), generation)
            if row["status"] == "terminal":
                raise AuthorityRefusal("stale_generation")
            if not hmac.compare_digest(str(row["adoption_digest"]), digest):
                raise AuthorityRefusal("permission_denied")
            if str(execution_id).startswith("admission-worker:") and int(row["owner_epoch"]) != epoch:
                raise AuthorityRefusal("stale_epoch")
            changed = conn.execute(
                "UPDATE worker_executions SET owner_epoch = ?, status = 'running' WHERE execution_id = ?",
                (epoch, execution_id),
            ).rowcount
            if changed != 1:
                raise AuthorityRefusal("stale_generation")
            return _record(_assignment(conn, str(execution_id), str(session_id), generation))

        return self._local.write(_do, setup=ensure_worker_tables)

    def verify_claim(
        self,
        *,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        adoption_secret: str,
    ) -> WorkerExecutionRecord:
        digest = _secret_digest(adoption_secret)

        def _read(conn: sqlite3.Connection) -> WorkerExecutionRecord:
            if not table_exists(conn, "worker_executions"):
                raise AuthorityRefusal("not_found")
            row = _assignment(conn, str(execution_id), str(session_id), generation)
            if not hmac.compare_digest(str(row["adoption_digest"]), digest):
                raise AuthorityRefusal("permission_denied")
            return _record(row)

        result = self._local.read(_read, default=None, missing_table_default=False)
        if result is None:
            raise AuthorityRefusal("not_found")
        return result

    def execution_session(self, *, execution_id: WorkerExecutionId) -> SessionId | None:
        if not execution_id:
            return None

        def _read(conn: sqlite3.Connection) -> SessionId | None:
            row = conn.execute(
                "SELECT session_id FROM worker_executions WHERE execution_id = ?", (execution_id,),
            ).fetchone()
            return None if row is None else SessionId(str(row[0]))

        return self._local.read(_read, default=None)

    def has_live_worker(self) -> bool:
        return self._local.read(
            lambda conn: conn.execute(
                "SELECT 1 FROM worker_executions WHERE status != 'terminal' LIMIT 1",
            ).fetchone()
            is not None,
            default=False,
        )

    def reserve_child(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        secret: str | WorkerDelegationPayload,
        profile_id: str,
        pid: int,
        birth: float,
        principal: str,
        max_concurrent_children: int,
        max_spawn_depth: int,
        refused: str | None = None,
    ) -> ChildReservation:
        payload = secret.payload if isinstance(secret, WorkerDelegationPayload) else {"secret": secret}

        def _handle(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            sec = p.get("secret") if isinstance(p, dict) else None
            if not isinstance(p, dict) or set(p) != {"secret"} or not isinstance(sec, str) or not 16 <= len(sec) <= 256:
                raise AuthorityRefusal("invalid_params")
            prefix = str(execution_id) + CHILD_SEPARATOR
            lo, hi = descendant_range(str(execution_id))
            live = conn.execute(
                "SELECT COUNT(*) FROM worker_executions WHERE execution_id >= ? AND execution_id < ? "
                "AND instr(substr(execution_id, ?), '/') = 0 AND status != 'terminal'",
                (lo, hi, len(prefix) + 1),
            ).fetchone()[0]
            refusal = refused
            if refusal is None and prefix.count(CHILD_SEPARATOR) > max_spawn_depth:
                refusal = "delegation_depth_exceeded"
            if refusal is None and live >= max_concurrent_children:
                refusal = "delegation_capacity"
            if refusal is not None:
                return {"refused": refusal}
            child_sid = new_session_id()
            child_eid = prefix + secrets.token_hex(8)
            scope = {
                "profile_id": profile_id,
                "pid": pid,
                "birth": birth,
                "session_id": child_sid,
                "execution_id": child_eid,
                "generation": 0,
                "secret": sec,
            }
            claim = admission_fingerprint(canonical_target=child_sid, payload=scope | {"principal": principal})
            conn.execute(
                "INSERT INTO worker_executions(execution_id, session_id, kind, owner_epoch, generation, status, adoption_digest) "
                "VALUES (?, ?, 'child', ?, 0, 'running', ?)",
                (child_eid, child_sid, epoch, _secret_digest(claim)),
            )
            return {"child": {"session_id": child_sid, "execution_id": child_eid, "generation": 0}}

        result = self._apply_receipt(
            epoch=epoch,
            execution_id=execution_id,
            session_id=session_id,
            generation=generation,
            sequence=sequence,
            operation="child.reserve",
            payload=payload,
            handlers={"child.reserve": _handle},
        )
        child = result.get("child")
        if child is None:
            return ChildReservation(refused=result["refused"])
        return ChildReservation(
            child=ChildExecution(
                session_id=SessionId(child["session_id"]),
                execution_id=WorkerExecutionId(child["execution_id"]),
                generation=ExecutionGeneration(child["generation"]),
            )
        )

    def persist_operation(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        operation: str,
        payload: Mapping[str, JsonValue],
    ) -> Mapping[str, JsonValue]:
        return self._apply_receipt(
            epoch=epoch,
            execution_id=execution_id,
            session_id=session_id,
            generation=generation,
            sequence=sequence,
            operation=operation,
            payload=dict(payload) if isinstance(payload, Mapping) else payload,
            handlers=self._local_handlers(),
        )

    def finish(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
    ) -> None:
        self._apply_receipt(
            epoch=epoch,
            execution_id=execution_id,
            session_id=session_id,
            generation=generation,
            sequence=sequence,
            operation="execution.finish",
            payload={},
            handlers=self._local_handlers(),
        )

    def acquire_turn_lease(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        lease: WorkerTurnLease,
    ) -> bool:
        return bool(
            self.persist_operation(
                epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
                sequence=sequence, operation="turn.acquire",
                payload={"holder": lease.holder, "ttl_seconds": lease.ttl_seconds},
            )["value"]
        )

    def renew_turn_lease(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        lease: WorkerTurnLease,
    ) -> bool:
        return bool(
            self.persist_operation(
                epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
                sequence=sequence, operation="turn.renew",
                payload={"holder": lease.holder, "ttl_seconds": lease.ttl_seconds},
            )["value"]
        )

    def cleanup_turn_lease(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        target_session_id: SessionId,
        holder: str,
    ) -> None:
        self.persist_operation(
            epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
            sequence=sequence, operation="turn.cleanup",
            payload={"target": target_session_id, "holder": holder},
        )

    # ── compression lock worker verbs ───────────────────────────────────────

    def acquire_compression_lock(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        lease: WorkerTurnLease,
    ) -> bool:
        return bool(
            self.persist_operation(
                epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
                sequence=sequence, operation="compression.lock.acquire",
                payload={"holder": lease.holder, "ttl_seconds": lease.ttl_seconds},
            )["value"]
        )

    def renew_compression_lock(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        lease: WorkerTurnLease,
    ) -> bool:
        return bool(
            self.persist_operation(
                epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
                sequence=sequence, operation="compression.lock.renew",
                payload={"holder": lease.holder, "ttl_seconds": lease.ttl_seconds},
            )["value"]
        )

    def compression_lock_holder(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
    ) -> str | None:
        val = self.persist_operation(
            epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
            sequence=sequence, operation="compression.lock.holder", payload={},
        )["value"]
        return None if val is None else str(val)

    def cleanup_compression_lock(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        target_session_id: SessionId,
        holder: str,
    ) -> None:
        self.persist_operation(
            epoch=epoch, execution_id=execution_id, session_id=session_id, generation=generation,
            sequence=sequence, operation="compression.cleanup",
            payload={"target": target_session_id, "holder": holder},
        )

    # ── WorkerReceiptReads ──────────────────────────────────────────────────

    def claim_origin(self, *, execution_id: WorkerExecutionId, session_id: SessionId) -> SessionId:
        del execution_id
        self._local.ensure_open()
        return session_id

    def publication_target(
        self,
        *,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        operation: str,
        payload: Mapping[str, JsonValue],
    ) -> SessionId:
        del execution_id, generation, sequence, operation, payload
        self._local.ensure_open()
        return session_id

    # ── WorkerDelegationLedger ──────────────────────────────────────────────

    def _ledger(
        self,
        operation: str,
        payload: Any,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        worker_pid: int,
        worker_birth: float,
        owner_started_at: int | None = None,
        probe_refused: str | None = None,
    ) -> Any:
        del worker_birth

        def _dispatch(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"delegation_id", "task", "dispatched_at", *_ROUTE})
            did = _text(p["delegation_id"], max_len=512)
            _number(p["dispatched_at"])
            if not isinstance(p["task"], dict) or set(p["task"]) - DELEGATION_TASK_KEYS:
                raise AuthorityRefusal("invalid_params")
            if p["parent_session_id"] != sid or p["origin_ui_session_id"] not in ("", sid) or p["origin_session_id"] not in ("", sid):
                raise AuthorityRefusal("permission_denied")
            if conn.execute("SELECT 1 FROM async_delegations WHERE delegation_id = ?", (did,)).fetchone():
                _owned_delegation(conn, sid, str(execution_id), did)
                raise AuthorityRefusal("admission_conflict")
            if probe_refused is not None:
                raise AuthorityRefusal(probe_refused)
            now = time.time()
            conn.execute(
                """INSERT INTO async_delegations
                   (delegation_id, origin_session, origin_ui_session_id, parent_session_id, state, dispatched_at,
                    updated_at, owner_pid, owner_started_at, task_json, origin_session_id, owner_execution_id)
                   VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    did, p["session_key"], p["origin_ui_session_id"], sid,
                    p["dispatched_at"], now, worker_pid, owner_started_at, json.dumps(p["task"]),
                    p["origin_session_id"], str(execution_id),
                ),
            )
            return {"value": None}

        def _complete(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"event", "result"} | ({"delivery"} if "delivery" in p else set()))
            event, delivery = p["event"], p.get("delivery", "pending")
            if (
                delivery not in COMPLETION_DELIVERIES
                or not isinstance(event, dict)
                or set(event) - DELEGATION_EVENT_KEYS
                or not isinstance(p["result"], dict)
                or event.get("type") != "async_delegation"
                or event.get("status") not in DELEGATION_COMPLETION_STATUSES
            ):
                raise AuthorityRefusal("invalid_params")
            row = _owned_delegation(conn, sid, str(execution_id), event.get("delegation_id"))
            if any(event.get(key, "") != (row[col] or "") for key, col in _ROUTE.items()):
                raise AuthorityRefusal("permission_denied")
            _number(event.get("completed_at"))
            if row["state"] != "running":
                raise AuthorityRefusal("admission_conflict")
            conn.execute(
                """UPDATE async_delegations SET state=?, completed_at=?, updated_at=?, event_json=?,
                   result_json=?, delivery_state=? WHERE delegation_id=?""",
                (
                    event["status"], event["completed_at"], time.time(),
                    json.dumps(event), json.dumps(p["result"]), delivery, event["delegation_id"],
                ),
            )
            return {"value": None}

        def _child(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"delegation_id", "entry"})
            row = _owned_delegation(conn, sid, str(execution_id), p["delegation_id"])
            entry = p["entry"]
            if not isinstance(entry, dict) or type(entry.get("task_index")) is not int or entry["task_index"] < 0:
                raise AuthorityRefusal("invalid_params")
            if row["state"] != "running":
                return {"value": None}
            previous = json.loads(row["result_json"] or "{}")
            results = [item for item in previous.get("results", []) if item.get("task_index") != entry["task_index"]]
            results.append(entry)
            conn.execute(
                "UPDATE async_delegations SET result_json=?, updated_at=? WHERE delegation_id=?",
                (json.dumps({"results": results, "partial": True}), time.time(), p["delegation_id"]),
            )
            return {"value": None}

        def _read(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"delegation_id"})
            row = _owned_delegation(conn, sid, str(execution_id), p["delegation_id"])
            return {
                "value": {
                    key: row[key]
                    for key in (
                        "delegation_id", "origin_session", "state", "dispatched_at",
                        "completed_at", "delivery_state", "delivery_attempts", "origin_session_id",
                    )
                }
                | {"result": json.loads(row["result_json"]) if row["result_json"] else None}
            }

        def _claim(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"delegation_id", "claim_id"})
            row = _owned_delegation(conn, sid, str(execution_id), p["delegation_id"])
            cid = _text(p["claim_id"], max_len=512)
            now = time.time()
            if row["state"] == "running":
                return {"value": False}
            changed = conn.execute(
                """UPDATE async_delegations SET delivery_claim=?, delivery_claimed_at=?,
                   delivery_attempts=delivery_attempts+1, updated_at=?
                   WHERE delegation_id=? AND delivery_state='pending'
                     AND (delivery_claim IS NULL OR delivery_claimed_at < ?)""",
                (cid, now, now, p["delegation_id"], now - 300),
            ).rowcount
            return {"value": changed == 1}

        def _settle(action: str) -> Callable[[sqlite3.Connection, str, Any], dict[str, Any]]:
            def _run(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
                _shape(p, {"delegation_id", "claim_id"})
                _owned_delegation(conn, sid, str(execution_id), p["delegation_id"])
                cid = _text(p["claim_id"], max_len=512)
                now = time.time()
                if action == "release":
                    capped = conn.execute(
                        """UPDATE async_delegations SET delivery_state='dropped', delivery_claim=NULL,
                           delivery_claimed_at=NULL, updated_at=?
                           WHERE delegation_id=? AND delivery_state='pending' AND delivery_claim=?
                             AND delivery_attempts>=?""",
                        (now, p["delegation_id"], cid, DELEGATION_MAX_DELIVERY_ATTEMPTS),
                    ).rowcount
                    if capped == 1:
                        return {"value": True}
                    changed = conn.execute(
                        """UPDATE async_delegations SET delivery_claim=NULL, delivery_claimed_at=NULL, updated_at=?
                           WHERE delegation_id=? AND delivery_state='pending' AND delivery_claim=?""",
                        (now, p["delegation_id"], cid),
                    ).rowcount
                    return {"value": changed == 1}
                update = _DELIVERY_UPDATES[action]
                changed = conn.execute(
                    f"""UPDATE async_delegations SET {update}, updated_at=:now,
                        delivery_claim=NULL, delivery_claimed_at=NULL
                        WHERE delegation_id=:did AND delivery_state='pending' AND delivery_claim=:cid""",
                    {"now": now, "did": p["delegation_id"], "cid": cid},
                ).rowcount
                return {"value": changed == 1}

            return _run

        def _unscheduled(conn: sqlite3.Connection, sid: str, p: Any) -> dict[str, Any]:
            _shape(p, {"delegation_id"})
            _owned_delegation(conn, sid, str(execution_id), p["delegation_id"])
            conn.execute("DELETE FROM async_delegations WHERE delegation_id=?", (p["delegation_id"],))
            return {"value": None}

        handlers = {
            "delegation.dispatch": _dispatch,
            "delegation.complete": _complete,
            "delegation.child": _child,
            "delegation.read": _read,
            "delegation.claim": _claim,
            "delegation.ack": _settle("ack"),
            "delegation.drop": _settle("drop"),
            "delegation.defer": _settle("defer"),
            "delegation.release": _settle("release"),
            "delegation.unscheduled": _unscheduled,
        }
        return self._apply_receipt(
            epoch=epoch,
            execution_id=execution_id,
            session_id=session_id,
            generation=generation,
            sequence=sequence,
            operation=operation,
            payload=payload,
            handlers=handlers,
        )["value"]

    def dispatch_delegation(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        dispatch: WorkerDelegationDispatch | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
        owner_started_at: int | None,
        probe_refused: Literal["permission_denied", "worker_not_live"] | None = None,
    ) -> None:
        self._ledger(
            "delegation.dispatch", delegation_payload(dispatch), epoch=epoch, execution_id=execution_id,
            session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
            worker_birth=worker_birth, owner_started_at=owner_started_at, probe_refused=probe_refused,
        )

    def complete_delegation(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        completion: WorkerDelegationCompletion | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> None:
        self._ledger(
            "delegation.complete", delegation_payload(completion), epoch=epoch, execution_id=execution_id,
            session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
            worker_birth=worker_birth,
        )

    def record_delegation_child(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        child: WorkerDelegationChild | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> None:
        self._ledger(
            "delegation.child", delegation_payload(child), epoch=epoch, execution_id=execution_id,
            session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
            worker_birth=worker_birth,
        )

    def read_delegation(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        delegation_id: str | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> WorkerDelegationView:
        return WorkerDelegationView(
            **self._ledger(
                "delegation.read", delegation_payload(delegation_id), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def claim_delegation_delivery(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        claim: WorkerDelegationClaim | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> bool:
        return bool(
            self._ledger(
                "delegation.claim", delegation_payload(claim), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def ack_delegation_delivery(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        claim: WorkerDelegationClaim | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> bool:
        return bool(
            self._ledger(
                "delegation.ack", delegation_payload(claim), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def drop_delegation_delivery(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        claim: WorkerDelegationClaim | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> bool:
        return bool(
            self._ledger(
                "delegation.drop", delegation_payload(claim), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def defer_delegation_delivery(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        claim: WorkerDelegationClaim | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> bool:
        return bool(
            self._ledger(
                "delegation.defer", delegation_payload(claim), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def release_delegation_delivery(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        claim: WorkerDelegationClaim | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> bool:
        return bool(
            self._ledger(
                "delegation.release", delegation_payload(claim), epoch=epoch, execution_id=execution_id,
                session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
                worker_birth=worker_birth,
            )
        )

    def withdraw_delegation(
        self,
        *,
        epoch: AuthorityEpoch,
        execution_id: WorkerExecutionId,
        session_id: SessionId,
        generation: ExecutionGeneration,
        sequence: int,
        delegation_id: str | WorkerDelegationPayload,
        worker_pid: int,
        worker_birth: float,
    ) -> None:
        self._ledger(
            "delegation.unscheduled", delegation_payload(delegation_id), epoch=epoch, execution_id=execution_id,
            session_id=session_id, generation=generation, sequence=sequence, worker_pid=worker_pid,
            worker_birth=worker_birth,
        )

    def pending_delegation_event(
        self, *, execution_id: WorkerExecutionId, session_id: SessionId, delegation_id: str,
    ) -> Mapping[str, JsonValue] | None:
        def _read(conn: sqlite3.Connection) -> Mapping[str, JsonValue] | None:
            row = conn.execute(
                """SELECT event_json FROM async_delegations
                   WHERE delegation_id = ? AND parent_session_id = ? AND owner_execution_id = ?
                     AND state != 'running' AND delivery_state = 'pending' AND event_json IS NOT NULL""",
                (delegation_id, session_id, execution_id),
            ).fetchone()
            return json.loads(row[0]) if row is not None else None

        return self._local.read(_read, default=None)


def _bind_unsupported_worker_verbs() -> None:
    """Attach explicit refusing methods for remote-only protocol verbs so ``isinstance(..., WorkerExecutionRepository)``
    succeeds under Python 3.12+ ``getattr_static`` protocol checks."""
    from typing_extensions import get_protocol_members

    def _make_refusal(verb: str) -> Callable[..., Any]:
        def _unsupported(self: Any, *args: Any, **kwargs: Any) -> Any:
            del self, args, kwargs
            refuse(f"worker_executions.{verb}")

        _unsupported.__name__ = verb
        return _unsupported

    for member in get_protocol_members(WorkerExecutionRepository):
        if not hasattr(AuroraWorkerExecutions, member):
            setattr(AuroraWorkerExecutions, member, _make_refusal(member))


_bind_unsupported_worker_verbs()
