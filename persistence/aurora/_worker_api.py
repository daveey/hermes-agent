"""Typed worker payload wrappers; all execution is supplied by CP reducers."""
from __future__ import annotations
import math
from collections.abc import Callable, Mapping
from typing import Any, Literal
from ..core.errors import AuthorityRefusal
from ..core.fences import AuthorityEpoch, ExecutionGeneration
from ..core.identity import JsonValue, SessionId
from ..workers.delegations import (WorkerDelegationChild, WorkerDelegationClaim, WorkerDelegationCompletion, WorkerDelegationDispatch, WorkerDelegationPayload, WorkerDelegationView, delegation_payload)
from ..workers.executions import WorkerExecutionId, WorkerExecutionRepository, WorkerTurnLease
from ._base import UnsupportedRepository, refuse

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

def _text(value: Any, *, max_len: int = 1024) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise AuthorityRefusal("invalid_params")
    return value

def _validate_lease_payload(payload: Any) -> tuple[str, float]:
    if not isinstance(payload, dict) or set(payload) != {"holder", "ttl_seconds"}:
        raise AuthorityRefusal("invalid_params")
    holder = _text(payload["holder"])
    ttl = payload["ttl_seconds"]
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or not 0.1 <= float(ttl) <= 3600.0:
        raise AuthorityRefusal("invalid_params")
    return holder, float(ttl)

def _shape(payload: Any, keys: set[str]) -> None:
    if not isinstance(payload, dict) or set(payload) != keys:
        raise AuthorityRefusal("invalid_params")

def _number(value: Any) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise AuthorityRefusal("invalid_params")

class AuroraWorkerExecutions(UnsupportedRepository):
    _name = "worker_executions"
    _protocol = WorkerExecutionRepository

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
