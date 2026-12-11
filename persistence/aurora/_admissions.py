"""Remote admission ledger over the control plane's ``/v1/runtime/admissions`` and ``/v1/sessions/{id}/admissions`` routes."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Literal, Optional

from ..authority.admissions import (
    ANY_HEAD,
    AdmissionGate,
    AdmissionRecord,
    AdmissionRepository,
    AdmissionResult,
    AdmissionStatus,
    AnyHead,
    ApiTargetClaim,
    CapturedResult,
    ClaimedAdmission,
    QueuedFold,
    QueuedReplacement,
    TranscriptRewrite,
    TurnBoundary,
    UnheldMedia,
    raise_gate,
)
from ..authority.vocabulary import STEERING
from ..core.errors import AuthorityRefusal, NotFound, PermanentStoreError, PersistenceError
from ..core.identity import SessionId
from ._base import Context, UnsupportedRepository
from ._codec import admission_record, claimed_admission
from ._transport import quote

if TYPE_CHECKING:
    from ..gateway.hosted_rooms import HostedMemberGuard

__all__ = ["AuroraAdmissions"]

logger = logging.getLogger(__name__)

_VALID_INTENTS = frozenset({"queue", "steer", "redirect"})
_VALID_OUTCOMES = frozenset({"completed", "interrupted", "rejected", "failed"})
_PENDING_STATUSES = frozenset({"queued", "started", "unknown"})
_PAGE_LIMIT = 500


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise AuthorityRefusal("invalid_params", field=field)
    return value


def _encode_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise AuthorityRefusal("invalid_params", field="payload")
    try:
        encoded = json.dumps(dict(payload), ensure_ascii=False, allow_nan=False)
        decoded = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_params", field="payload", detail=str(exc)) from exc
    if not isinstance(decoded, dict):
        raise AuthorityRefusal("invalid_params", field="payload")
    return decoded


def _encode_result(result: Mapping[str, Any] | None) -> Optional[str]:
    if result is None:
        return None
    try:
        return json.dumps(dict(result), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_params", field="result", detail=str(exc)) from exc


def _parse_result(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _not_found(entity: str, entity_id: str) -> AuthorityRefusal:
    return AuthorityRefusal("not_found", field=entity, detail=f"{entity} {entity_id} not found")


class AuroraAdmissions(UnsupportedRepository):
    """``AdmissionRepository`` backed by the control plane's runtime admission endpoints."""

    _name = "admissions"
    _protocol = AdmissionRepository

    def __init__(self, ctx: Context, *, read_context: Context | None = None) -> None:
        super().__init__(ctx)
        self._read_ctx = read_context if read_context is not None else ctx
        from .coordination_cp.receipt_storage import ResultStorage
        from .coordination_cp.snapshots import Snapshots

        self._results = ResultStorage(Snapshots(ctx.transport))

    # ── internal helpers ──

    def _get_raw(self, admission_id: str, *, label_only: bool = False) -> Optional[dict[str, Any]]:
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from ._runtime_physical import admissions

            rows = admissions(ctx, admission_id=admission_id)
            return rows[0] if rows else None
        out = ctx.transport.request(
            "GET", f"/v1/admissions/{quote(admission_id)}",
            query={"profile_name": ctx.profile, **ctx.runtime_fields(), **({"label_only": "true"} if label_only else {})},
            entity="admission", entity_id=str(admission_id),
        )
        if not out:
            return None
        row = out.get("admission")
        if not isinstance(row, dict) or "admission_id" not in row:
            return None
        if row.get("profile_name") not in (None, "", ctx.profile):
            return None
        return row

    def _list_runtime_raw(self, *, statuses: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
        """Scan only the pending backlog, never the profile's terminal history."""
        wanted = frozenset(statuses) if statuses is not None else frozenset()
        if not wanted or not wanted <= _PENDING_STATUSES:
            raise ValueError("statuses must be a non-empty subset of queued, started, unknown")
        return self._read_runtime_raw(statuses=wanted)

    def _read_runtime_raw(
        self, *, statuses: Optional[Iterable[str]] = None,
        request_id: str | None = None, principal_id: str | None = None, has_media: bool = False,
    ) -> list[dict[str, Any]]:
        """Page ``GET /v1/runtime/admissions`` using keyset ``after_seq`` / ``next_after_seq``."""
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from ._runtime_physical import admissions

            return admissions(ctx, statuses=statuses, request_id=request_id,
                              principal_id=principal_id, has_media=has_media)
        status_csv = ",".join(sorted(set(statuses))) if statuses else None
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        after_seq: Optional[int] = None
        while True:
            query: dict[str, Any] = {"profile_name": ctx.profile, **ctx.runtime_fields(), "limit": _PAGE_LIMIT}
            if request_id is not None:
                query["request_id"] = request_id
            if principal_id is not None:
                query["principal_id"] = principal_id
            if has_media:
                query["has_media"] = "true"
            if status_csv:
                query["statuses"] = status_csv
            if after_seq is not None:
                query["after_seq"] = after_seq
            out = ctx.transport.request("GET", "/v1/runtime/admissions", query=query, entity="admission")
            if not out:
                break
            rows = [r for r in (out.get("admissions") or ()) if isinstance(r, dict) and "admission_id" in r]
            for row in rows:
                aid = str(row["admission_id"])
                if aid in seen or row.get("profile_name") not in (None, "", ctx.profile):
                    continue
                seen.add(aid)
                collected.append(row)
            next_after = out.get("next_after_seq")
            if not out.get("has_more") or next_after is None:
                break
            next_seq = int(next_after)
            if after_seq is not None and next_seq <= after_seq:
                break
            after_seq = next_seq
        collected.sort(key=lambda r: int(r.get("seq") or 0))
        return collected

    def _check_epoch(self, epoch: int) -> None:
        if self._ctx.coordination_owner is not None:
            from ._runtime_physical import observation

            if observation(self._ctx)["epoch"] != epoch:
                raise AuthorityRefusal("stale_epoch", field="epoch")
            return
        out = self._ctx.transport.request(
            "GET", "/v1/runtime/epochs/latest", query={"profile_name": self._ctx.profile, **self._ctx.runtime_fields()}, entity="runtime_epoch",
        )
        current = (out or {}).get("epoch")
        if current is None or int(current) != int(epoch):
            raise AuthorityRefusal("stale_epoch", field="epoch")

    # ── writes ──

    def admit(
        self,
        *,
        epoch: int,
        principal_id: str,
        session_id: str,
        request_id: str,
        payload: Mapping[str, Any],
        intent: Literal["queue", "steer", "redirect"] = "queue",
        gate: AdmissionGate = None,
        replaces: QueuedReplacement | None = None,
        supersedes: str | None = None,
        api_target: ApiTargetClaim | None = None,
        rewrite: TranscriptRewrite | None = None,
        hosted: HostedMemberGuard | None = None,
        fold: QueuedFold | None = None,
    ) -> tuple[AdmissionRecord, bool]:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(principal_id, "principal_id")
        _require_text(session_id, "session_id")
        _require_text(request_id, "request_id")
        if intent not in _VALID_INTENTS:
            raise AuthorityRefusal("invalid_params", field="intent")
        clean_payload = _encode_payload(payload)
        if ctx.coordination_owner is not None:
            from ._admission_physical import admit

            out = admit(ctx, epoch=epoch, principal_id=principal_id, session_id=session_id, request_id=request_id,
                        payload=clean_payload, intent=intent, gate=gate, replaces=replaces, supersedes=supersedes,
                        hosted=hosted, fold=fold, api_target=api_target)
            stored = (out or {}).get("admission")
            if not isinstance(stored, dict):
                raise PermanentStoreError(f"aurora admit on {session_id!r}: missing admission in response")
            return admission_record(stored), not bool((out or {}).get("replayed"))

        # Exact replays bypass the gate; check existing row only when a gate or pre-insert replacement is present.
        if gate is not None or replaces is not None or supersedes is not None or fold is not None:
            existing = self.find(principal_id=principal_id, session_id=session_id, request_id=request_id)
            if existing is None:
                raise_gate(gate)
                if replaces is not None:
                    old = self.get(admission_id=replaces.admission_id)
                    if old is None or old.status is not AdmissionStatus.QUEUED:
                        raise AuthorityRefusal("admission_started", field="replaces")
                    self.cancel(epoch=epoch, admission_id=replaces.admission_id)
                if supersedes is not None:
                    old = self.get(admission_id=supersedes)
                    if old is None or old.status is not AdmissionStatus.QUEUED or old.target_session_id != session_id:
                        raise AuthorityRefusal("stale_generation", field="supersedes")
                    self.cancel(epoch=epoch, admission_id=supersedes)
                if fold is not None:
                    pending = [r for r in self.list(session_id=session_id, pending_only=True)
                               if r.status is AdmissionStatus.QUEUED and r.admission_id not in fold.skip_ids]
                    if not pending or pending[-1].admission_id != fold.admission_id:
                        raise AuthorityRefusal("stale_generation", field="fold")
                    self.cancel(epoch=epoch, admission_id=fold.admission_id)

        admit_body: dict[str, Any] = {
            "epoch": epoch,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
            "principal_id": principal_id,
            "request_id": request_id,
            "intent": intent,
            "payload": clean_payload,
        }
        if ctx.relational_receipts and ctx.runtime_scope is not None:
            from ._admission_physical import receipt_target
            session_id, raw_receipt = receipt_target(ctx, session_id)
            if raw_receipt is not None:
                admit_body["relational_receipt"] = raw_receipt
        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/admissions",
            body=admit_body,
            entity="session",
            entity_id=session_id,
            missing=lambda: _not_found("session", session_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora admit on {session_id!r}: missing admission in response")
        return admission_record(stored), not bool((out or {}).get("replayed"))

    def claim(
        self,
        *,
        epoch: int,
        session_id: str,
        gate: AdmissionGate = None,
        head: str | None | AnyHead = ANY_HEAD,
        retained_origin_guard: dict | None = None,
        relational_receipt: str | None = None,
    ) -> ClaimedAdmission | Literal[False] | None:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(session_id, "session_id")
        if ctx.coordination_owner is None:
            raise_gate(gate)
        if ctx.relational_receipts and (ctx.coordination_owner is not None or ctx.runtime_scope is not None):
            from ._admission_physical import receipt_target
            session_id, relational_receipt = receipt_target(ctx, session_id, relational_receipt)

        if head is None and ctx.coordination_owner is None:
            # Explicit head=None asserts that nothing is queued.
            self._check_epoch(epoch)
            pending = self.list(session_id=session_id, pending_only=True)
            if any(r.status is AdmissionStatus.UNKNOWN for r in pending):
                raise AuthorityRefusal("unknown_execution", field="session_id")
            if any(r.status is AdmissionStatus.STARTED for r in pending):
                return None
            if any(r.status is AdmissionStatus.QUEUED for r in pending):
                return False
            return None

        body: dict[str, Any] = {"epoch": epoch, "profile_name": ctx.profile, **ctx.runtime_fields()}
        if relational_receipt is not None:
            body['relational_receipt'] = relational_receipt
        if retained_origin_guard is not None:
            if ctx.coordination_owner is None:
                raise AuthorityRefusal('owner_mismatch')
            body['retained_origin_guard'] = retained_origin_guard
        if ctx.coordination_owner is not None:
            decided = gate() if callable(gate) else gate
            body.update(gate=asdict(decided) if decided is not None else None, expect_empty=head is None)
        if head is not ANY_HEAD and head is not None:
            body["head_admission_id"] = str(head)

        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/admissions/claim",
            body=body,
            entity="session",
            entity_id=session_id,
            missing=lambda: _not_found("session", session_id),
        )
        if not out:
            return None
        if out.get("head_changed"):
            return False
        raw = out.get("admission")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise PermanentStoreError(f"aurora claim on {session_id!r}: malformed admission in response")
        return claimed_admission(raw)

    def return_claim(
        self,
        *,
        epoch: int,
        admission_id: str,
        generation: int,
        queued_owner_epoch: int | None,
    ) -> AdmissionRecord:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        body: dict[str, Any] = {
            "epoch": epoch,
            "generation": generation,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
        }
        if queued_owner_epoch is not None:
            body["queued_owner_epoch"] = queued_owner_epoch
        out = ctx.transport.request(
            "POST",
            f"/v1/admissions/{quote(admission_id)}/return-claim",
            body=body,
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora return_claim on {admission_id!r}: missing admission in response")
        return admission_record(stored)

    def settle(
        self,
        *,
        epoch: int,
        admission_id: str,
        generation: int,
        outcome: Literal["completed", "interrupted", "rejected", "failed"],
        result: Mapping[str, Any] | None = None,
        transfers: Mapping[str, bool] | None = None,
        boundary: TurnBoundary | None = None,
    ) -> AdmissionRecord:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        if outcome not in _VALID_OUTCOMES:
            raise AuthorityRefusal("invalid_params", field="outcome")

        body: dict[str, Any] = {
            "epoch": epoch,
            "expected_owner_epoch": epoch,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
            "status": "terminal",
            "outcome": outcome,
            "expected_status": "started",
            "expected_generation": generation,
        }
        encoded_result = self._results.store(_encode_result(result))
        if encoded_result is not None:
            body["result"] = encoded_result
        if transfers:
            body["transfers"] = {str(k): bool(v) for k, v in transfers.items()}

        out = ctx.transport.request(
            "PATCH",
            f"/v1/admissions/{quote(admission_id)}",
            body=body,
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora settle on {admission_id!r}: missing admission in response")
        record = admission_record(stored)
        if boundary is not None and boundary.notice:
            from ..conversation.messages import NewMessage
            from ._messages import AuroraMessages

            try:
                AuroraMessages(ctx).append(
                    SessionId(record.target_session_id),
                    NewMessage(
                        role="assistant",
                        content=boundary.notice,
                        display_kind="turn_boundary",
                        display_metadata=dict(boundary.display_metadata) if boundary.display_metadata else None,
                    ),
                )
            except PersistenceError as exc:  # best-effort boundary note after settlement committed
                logger.debug(
                    "Best-effort turn boundary append failed after settling admission %s (session %s): %s",
                    admission_id,
                    record.target_session_id,
                    exc,
                )
        return record

    def cancel(self, *, epoch: int, admission_id: str) -> AdmissionRecord:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        current = self.get(admission_id=admission_id)
        if current is None:
            raise _not_found("admission", admission_id)
        if current.status is AdmissionStatus.UNKNOWN:
            raise AuthorityRefusal("unknown_execution", field="admission_id")
        if current.status is AdmissionStatus.STARTED:
            raise AuthorityRefusal("stale_generation", field="admission_id")
        if current.status is AdmissionStatus.TERMINAL:
            if current.outcome == STEERING:
                raise AuthorityRefusal("stale_generation", field="admission_id")
            self._check_epoch(epoch)
            return current
        out = ctx.transport.request(
            "PATCH",
            f"/v1/admissions/{quote(admission_id)}",
            body={
                "epoch": epoch,
                "profile_name": ctx.profile, **ctx.runtime_fields(),
                "status": "terminal",
                "outcome": "cancelled",
                "expected_status": "queued",
            },
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora cancel on {admission_id!r}: missing admission in response")
        return admission_record(stored)

    def steer(self, *, epoch: int, admission_id: str, generation: int) -> tuple[AdmissionRecord, bool]:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        out = ctx.transport.request(
            "PATCH",
            f"/v1/admissions/{quote(admission_id)}",
            body={
                "epoch": epoch,
                "profile_name": ctx.profile, **ctx.runtime_fields(),
                "status": "terminal",
                "outcome": STEERING,
                "steer_generation": generation,
            },
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora steer on {admission_id!r}: missing admission in response")
        return admission_record(stored), not bool((out or {}).get("replayed"))

    def revert_steer(self, *, epoch: int, admission_id: str, generation: int) -> bool:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        out = ctx.transport.request(
            "PATCH",
            f"/v1/admissions/{quote(admission_id)}",
            body={
                "epoch": epoch,
                "profile_name": ctx.profile, **ctx.runtime_fields(),
                "revert_steer": True,
                "expected_generation": generation,
            },
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        return bool((out or {}).get("reverted"))

    def _reconcile_unknown_transfers(
        self,
        *,
        epoch: int,
        generation: int,
        transfers: Mapping[str, bool] | None,
    ) -> None:
        """Reconcile steer transfers after marking an Aurora admission ``unknown``.

        Older ``hermes-control-plane`` builds apply inline ``transfers`` only when ``status == 'terminal'``.
        Undelivered steers are reverted back to ``queued`` via ``revert_steer``; delivered steers are marked
        ``terminal/interrupted`` so no user input is left stranded in ``steering``.
        """
        if not transfers:
            return
        ctx: Context = self._ctx
        for steer_id, delivered in transfers.items():
            if not delivered:
                try:
                    self.revert_steer(epoch=epoch, admission_id=str(steer_id), generation=generation)
                except NotFound:
                    pass
                except AuthorityRefusal as exc:
                    if exc.reason not in {"stale_generation", "not_found"}:
                        raise
            else:
                try:
                    ctx.transport.request(
                        "PATCH",
                        f"/v1/admissions/{quote(str(steer_id))}",
                        body={
                            "epoch": epoch,
                            "expected_owner_epoch": epoch,
                            "profile_name": ctx.profile, **ctx.runtime_fields(),
                            "status": "terminal",
                            "outcome": "interrupted",
                            "expected_status": "terminal",
                            "expected_generation": generation,
                        },
                        entity="admission",
                        entity_id=str(steer_id),
                        missing=lambda sid=str(steer_id): _not_found("admission", sid),
                    )
                except NotFound:
                    pass
                except AuthorityRefusal as exc:
                    if exc.reason not in {"stale_generation", "not_found"}:
                        raise

    def mark_unknown(
        self,
        *,
        epoch: int,
        admission_id: str,
        generation: int,
        transfers: Mapping[str, bool] | None = None,
    ) -> Literal["unknown", "terminal"]:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        current = self.get(admission_id=admission_id)
        if current is None:
            raise _not_found("admission", admission_id)
        if current.status in (AdmissionStatus.UNKNOWN, AdmissionStatus.TERMINAL):
            if current.owner_epoch != epoch or current.generation != generation:
                raise AuthorityRefusal("stale_generation", field="admission_id")
            if current.status is AdmissionStatus.UNKNOWN:
                self._reconcile_unknown_transfers(epoch=epoch, generation=generation, transfers=transfers)
                return "unknown"
            return "terminal"
        if current.status is not AdmissionStatus.STARTED:
            raise AuthorityRefusal("stale_generation", field="admission_id")
        body: dict[str, Any] = {
            "epoch": epoch,
            "expected_owner_epoch": epoch,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
            "status": "unknown",
            "expected_status": "started",
            "expected_generation": generation,
        }
        if transfers:
            body["transfers"] = {str(k): bool(v) for k, v in transfers.items()}
        try:
            out = ctx.transport.request(
                "PATCH",
                f"/v1/admissions/{quote(admission_id)}",
                body=body,
                entity="admission",
                entity_id=admission_id,
                missing=lambda: _not_found("admission", admission_id),
            )
        except AuthorityRefusal as exc:
            if exc.reason == "stale_generation":
                reread = self.get(admission_id=admission_id)
                if (
                    reread is not None
                    and reread.owner_epoch == epoch
                    and reread.generation == generation
                    and reread.status in (AdmissionStatus.UNKNOWN, AdmissionStatus.TERMINAL)
                ):
                    if reread.status is AdmissionStatus.UNKNOWN:
                        self._reconcile_unknown_transfers(epoch=epoch, generation=generation, transfers=transfers)
                        return "unknown"
                    return "terminal"
            raise
        stored = (out or {}).get("admission")
        status = str(stored.get("status") if isinstance(stored, dict) else "unknown")
        if status == "terminal":
            return "terminal"
        self._reconcile_unknown_transfers(epoch=epoch, generation=generation, transfers=transfers)
        return "unknown"

    def rehome_queued(
        self, *, epoch: int, old_session_id: str, new_session_id: str, principal_prefix: str
    ) -> list[str]:
        ctx: Context = self._ctx
        ctx.require_writable()
        pending = self.list(session_id=old_session_id, pending_only=True)
        if any(r.status is AdmissionStatus.UNKNOWN for r in pending):
            return []
        moved: list[str] = []
        for row in pending:
            if row.status is not AdmissionStatus.QUEUED or not row.principal_id.startswith(principal_prefix):
                continue
            self.cancel(epoch=epoch, admission_id=row.admission_id)
            new_row, _ = self.admit(
                epoch=epoch,
                principal_id=row.principal_id,
                session_id=new_session_id,
                request_id=row.request_id,
                payload=row.payload,
                intent=row.intent.value,
            )
            moved.append(new_row.admission_id)
        return moved

    def retarget_local_automation(
        self, *, epoch: int, session_id: str, principal_id: str, old_targets: Iterable[str], new_target: str
    ) -> list[str]:
        ctx: Context = self._ctx
        ctx.require_writable()
        old_set = set(old_targets)
        if not old_set:
            return []
        pending = self.list(session_id=session_id, pending_only=True)
        if any(r.status is AdmissionStatus.UNKNOWN for r in pending):
            return []
        retargeted: list[str] = []
        for row in pending:
            if row.status is not AdmissionStatus.QUEUED or row.principal_id != principal_id:
                continue
            auto = row.payload.get("local_automation_v1")
            if not isinstance(auto, Mapping) or auto.get("target") not in old_set:
                continue
            updated_payload = dict(row.payload)
            updated_payload["local_automation_v1"] = {**auto, "target": new_target}
            ctx.transport.request(
                "PATCH",
                f"/v1/admissions/{quote(row.admission_id)}",
                body={
                    "epoch": epoch,
                    "profile_name": ctx.profile, **ctx.runtime_fields(),
                    "expected_status": "queued",
                    "payload": updated_payload,
                },
                entity="admission",
                entity_id=row.admission_id,
            )
            retargeted.append(row.admission_id)
        return retargeted

    def recover(self, *, epoch: int) -> int:
        ctx: Context = self._ctx
        ctx.require_writable()
        out = ctx.transport.request(
            "POST",
            "/v1/runtime/recover",
            body={"epoch": epoch, "profile_name": ctx.profile, **ctx.runtime_fields()},
            entity="runtime",
        )
        return int((out or {}).get("recovered") or 0)

    def recover_selected(self, *, epoch: int, session_ids: list[str]) -> int:
        """Recover only explicitly selected physical sessions, without epoch allocation.

        Same-epoch work is not proof of a dead executor and remains untouched by CP.
        A refusal, lost response or malformed ACK is never retried here.
        """
        from .coordination_cp.selected_runtime import recover
        return recover(self._ctx, epoch=epoch, session_ids=session_ids)

    def resolve_unknown(
        self,
        *,
        epoch: int,
        admission_id: str,
        generation: int,
        notice: str | None = None,
        captured: CapturedResult | None = None,
    ) -> AdmissionRecord:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(admission_id, "admission_id")
        raw = self._get_raw(admission_id)
        if raw is None:
            raise _not_found("admission", admission_id)
        current = admission_record(raw)
        if current.status is AdmissionStatus.TERMINAL and current.generation == generation:
            stored_result = raw.get("result")
            terminal_result = self._results.load(stored_result) if isinstance(stored_result, str) else stored_result
            if current.outcome == "interrupted" or _parse_result(terminal_result) is not None:
                self._check_epoch(epoch)
                return current
        if current.status is not AdmissionStatus.UNKNOWN or current.generation != generation:
            raise AuthorityRefusal("stale_generation", field="admission_id")

        use_captured = captured is not None and current.owner_epoch == epoch
        outcome = captured.outcome if use_captured and captured is not None else "interrupted"
        body: dict[str, Any] = {
            "epoch": epoch,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
            "status": "terminal",
            "outcome": outcome,
            "expected_status": "unknown",
            "expected_generation": generation,
        }
        if use_captured and captured is not None:
            body["result"] = self._results.store(_encode_result(captured.result))
        out = ctx.transport.request(
            "PATCH",
            f"/v1/admissions/{quote(admission_id)}",
            body=body,
            entity="admission",
            entity_id=admission_id,
            missing=lambda: _not_found("admission", admission_id),
        )
        stored = (out or {}).get("admission")
        if not isinstance(stored, dict):
            raise PermanentStoreError(f"aurora resolve_unknown on {admission_id!r}: missing admission in response")
        return admission_record(stored)

    def compact_api_payloads(self, *, admission_ids: Sequence[str]) -> int:
        self._ctx.require_writable()
        return 0

    def unheld_media(
        self, references: Sequence[Mapping[str, Any]], *, after_id: int, retain_history: bool, media_root: str
    ) -> UnheldMedia:
        held: set[str] = set()
        for raw in self._list_runtime_raw(statuses=_PENDING_STATUSES):
            payload = raw.get("payload")
            if not isinstance(payload, Mapping):
                continue
            for section_key in ("attachments_v1", "native_text_v1"):
                section = payload.get(section_key)
                if not isinstance(section, Mapping):
                    continue
                for item in section.get("media") or ():
                    if isinstance(item, Mapping) and isinstance(item.get("path"), str):
                        held.add(item["path"])
        candidates = tuple(
            ref for ref in references
            if isinstance(ref, Mapping) and isinstance(ref.get("path"), str) and ref["path"] not in held
        )
        return UnheldMedia(candidates=candidates, held=frozenset(held))

    def record_retired_media(self, references: Sequence[Mapping[str, Any]]) -> None:
        self._ctx.require_writable()

    def drop_retired_candidates(self, keys: Sequence[str]) -> None:
        self._ctx.require_writable()

    # ── reads ──

    def find(self, *, principal_id: str, session_id: str, request_id: str) -> AdmissionRecord | None:
        if self._ctx.coordination_owner is not None and self._ctx.relational_receipts:
            from ._admission_physical import prior_admission, receipt_target
            _, raw = receipt_target(self._ctx, session_id)
            prior = prior_admission(self._ctx, raw, principal_id=principal_id, request_id=request_id)
            if prior is not None:
                return admission_record(prior)
        for row in self.list(session_id=session_id, pending_only=False):
            if row.principal_id == principal_id and row.request_id == request_id:
                return row
        return None

    def match(
        self,
        *,
        request_id: str | None = None,
        admission_id: str | None = None,
        principal_id: str | None = None,
        session_id: str | None = None,
        include_retired: bool = False,
    ) -> list[AdmissionRecord]:
        if session_id is not None and self._ctx.coordination_owner is not None and self._ctx.relational_receipts:
            from ._admission_physical import receipt_target
            session_id, _ = receipt_target(self._ctx, session_id)
        if admission_id is not None:
            found = self.get(admission_id=admission_id)
            rows = [found] if found is not None else []
        elif session_id is not None:
            rows = self.list(session_id=session_id, pending_only=False)
        else:
            if request_id is None and principal_id is None:
                raise ValueError("match requires an admission, session, request, or principal selector")
            rows = [admission_record(r) for r in self._read_runtime_raw(
                request_id=request_id, principal_id=principal_id,
            )]
        return [
            r for r in rows
            if (request_id is None or r.request_id == request_id)
            and (principal_id is None or r.principal_id == principal_id)
            and (session_id is None or r.target_session_id == session_id)
        ]

    def list(self, *, session_id: str, pending_only: bool = True) -> list[AdmissionRecord]:
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from ._runtime_physical import admissions

            if ctx.relational_receipts:
                from ._admission_physical import receipt_target
                session_id, _ = receipt_target(ctx, session_id)
            return [admission_record(row) for row in admissions(
                ctx, session_id=session_id, statuses=_PENDING_STATUSES if pending_only else None,
            )]
        rows: list[AdmissionRecord] = []
        seen: set[str] = set()
        after_seq: Optional[int] = None
        while True:
            query: dict[str, Any] = {
                "profile_name": ctx.profile,
                **ctx.runtime_fields(),
                "pending_only": "true" if pending_only else "false",
                "limit": _PAGE_LIMIT,
            }
            if after_seq is not None:
                query["after_seq"] = after_seq
            out = ctx.transport.request(
                "GET",
                f"/v1/sessions/{quote(session_id)}/admissions",
                query=query,
                entity="session",
                entity_id=session_id,
            )
            if not out:
                break
            for raw in out.get("admissions") or ():
                if not isinstance(raw, dict) or "admission_id" not in raw:
                    continue
                aid = str(raw["admission_id"])
                if aid in seen or raw.get("profile_name") not in (None, "", ctx.profile):
                    continue
                seen.add(aid)
                rows.append(admission_record(raw))
            next_after = out.get("next_after_seq")
            if not out.get("has_more") or next_after is None:
                break
            next_seq = int(next_after)
            if after_seq is not None and next_seq <= after_seq:
                break
            after_seq = next_seq
        rows.sort(key=lambda r: r.seq)
        return rows

    def get(self, *, admission_id: str) -> AdmissionRecord | None:
        raw = self._get_raw(admission_id)
        return admission_record(raw) if raw is not None else None

    def get_label(self, *, admission_id: str) -> AdmissionRecord | None:
        """Explicit label-only observation for mixed-authority id resolution.

        The legacy global ID GET is not proof of label custody. Never turn its
        physical row into a second candidate or grant a label write from it.
        """
        if self._ctx.coordination_owner is not None:
            raise AuthorityRefusal("owner_mismatch", field="label_admission")
        raw = self._get_raw(admission_id, label_only=True)
        return admission_record(raw) if raw is not None else None

    def latest_admission(self, *, session_id: str, payload_marker: str) -> AdmissionRecord | None:
        rows = self.list(session_id=session_id, pending_only=False)
        for row in reversed(rows):
            if payload_marker in row.payload:
                return row
        return None

    def settled_result(
        self, *, admission_id: str, epoch: int | None = None, generation: int | None = None
    ) -> AdmissionResult | None:
        if (epoch is None) != (generation is None):
            raise ValueError("settled_result takes epoch and generation together or not at all")
        if epoch is not None:
            self._check_epoch(epoch)
        raw = self._get_raw(admission_id)
        if raw is None:
            raise _not_found("admission", admission_id)
        record = admission_record(raw)
        stored_result = raw.get("result")
        parsed = _parse_result(self._results.load(stored_result) if isinstance(stored_result, str) else stored_result)
        if epoch is None:
            if record.status is AdmissionStatus.TERMINAL and parsed is not None:
                return AdmissionResult(record=record, result=parsed)
            return None
        if record.owner_epoch != epoch or record.generation != generation:
            raise AuthorityRefusal("stale_generation", field="admission_id")
        if record.status is not AdmissionStatus.TERMINAL:
            return AdmissionResult(record=record, result=None)
        if parsed is None:
            raise AuthorityRefusal("storage_unavailable", field="result")
        return AdmissionResult(record=record, result=parsed)

    def retired_replay(
        self,
        *,
        epoch: int,
        principal_id: str,
        session_id: str,
        request_id: str,
        payload: Mapping[str, Any],
        intent: Literal["queue", "steer", "redirect"] = "queue",
    ) -> AdmissionRecord | None:
        return None

    def pending_targets(self, *, statuses: frozenset[str], principal_id: str | None = None) -> frozenset[str]:
        if not statuses:
            return frozenset()
        rows = [admission_record(r) for r in self._list_runtime_raw(statuses=statuses)]
        return frozenset(
            r.target_session_id
            for r in rows
            if r.status.value in statuses and (principal_id is None or r.principal_id == principal_id)
        )

    def list_pending(self) -> list[AdmissionRecord]:
        return [admission_record(r) for r in self._list_runtime_raw(statuses=_PENDING_STATUSES)]

    def list_unknown(self) -> list[AdmissionRecord]:
        return [admission_record(r) for r in self._list_runtime_raw(statuses=("unknown",))]

    def has_pending(self, *, session_ids: Sequence[str] = (), statuses: frozenset[str] | None = None) -> bool:
        wanted = statuses if statuses is not None else _PENDING_STATUSES
        if not wanted:
            return False
        targets = tuple(dict.fromkeys(str(s) for s in session_ids if s))
        if len(targets) == 1:
            rows = self.list(session_id=targets[0], pending_only=(wanted <= _PENDING_STATUSES))
            return any(r.status.value in wanted for r in rows)
        rows = [admission_record(r) for r in self._list_runtime_raw(statuses=wanted)]
        if not targets:
            return any(r.status.value in wanted for r in rows)
        target_set = set(targets)
        return any(r.target_session_id in target_set and r.status.value in wanted for r in rows)

    def ledger_busy(self, session_id: str, target: str) -> bool:
        ids = (session_id,) if (not target or target == session_id) else (session_id, target)
        return self.has_pending(session_ids=ids, statuses=_PENDING_STATUSES)

    def webhook_ingress_payloads(self, *, chat_id: str) -> list[Mapping[str, Any]]:
        out: list[Mapping[str, Any]] = []
        for rec in (
            rec for sid in self._webhook_session_ids()
            for rec in self.list(session_id=sid, pending_only=False)
        ):
            native = rec.payload.get("native_text_v1")
            if not isinstance(native, Mapping) or native.get("automation"):
                continue
            source = native.get("source")
            if not isinstance(source, Mapping):
                continue
            if source.get("platform") == "webhook" and str(source.get("chat_id") or "") == str(chat_id):
                out.append(rec.payload)
        return out

    def _webhook_session_ids(self, *, open_only: bool = False) -> list[str]:
        """Scope webhook reads to their sessions, not the full runtime ledger."""
        from ..conversation.sessions import SessionQuery, SessionWindow
        from ._sessions import AuroraSessions

        sessions = AuroraSessions(self._read_ctx)
        entries = sessions.list_sessions(
            SessionQuery(
                sources=("webhook",),
                include_archived=True,
                include_hidden=True,
                include_pinned=True,
                include_children=True,
                include_subagents=True,
            ),
            SessionWindow(limit=None),
        )
        return [
            str(entry.session.session_id)
            for entry in entries
            if entry.session.source == "webhook" and (not open_only or entry.session.ended_at is None)
        ]

    def unfinalized_webhook_admissions(self) -> list[str]:
        result: list[str] = []
        for sid in self._webhook_session_ids(open_only=True):
            for rec in self.list(session_id=sid, pending_only=False):
                if rec.status is not AdmissionStatus.TERMINAL:
                    continue
                if rec.generation is None or rec.generation <= 0:
                    continue
                native = rec.payload.get("native_text_v1")
                if not isinstance(native, Mapping) or native.get("automation"):
                    continue
                source = native.get("source")
                if not isinstance(source, Mapping) or source.get("platform") != "webhook":
                    continue
                result.append(rec.admission_id)
        return result

    def terminal_ids(self, admission_ids: Sequence[str]) -> frozenset[str]:
        found: set[str] = set()
        for aid in dict.fromkeys(admission_ids):
            rec = self.get(admission_id=aid)
            if rec is not None and rec.status is AdmissionStatus.TERMINAL:
                found.add(aid)
        return frozenset(found)

    def api_compaction_candidates(self) -> list[str]:
        return []

    def history_mentions(self, references: Sequence[Mapping[str, Any]]) -> tuple[int, frozenset[str]]:
        return 0, frozenset()

    def settled_media(self) -> list[Sequence[Mapping[str, Any]]]:
        media_lists: list[Sequence[Mapping[str, Any]]] = []
        for raw in self._read_runtime_raw(statuses=("terminal",), has_media=True):
            rec = admission_record(raw)
            items: list[Mapping[str, Any]] = []
            for section_key in ("attachments_v1", "native_text_v1"):
                section = rec.payload.get(section_key)
                if isinstance(section, Mapping):
                    for item in section.get("media") or ():
                        if isinstance(item, Mapping):
                            items.append(item)
            if items:
                media_lists.append(tuple(items))
        return media_lists

    def retired_candidates(self, kind: Literal["media", "spillover"]) -> list[tuple[str, Any]]:
        return []
