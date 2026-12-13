"""Runtime epochs, fenced mutations and authority state over the control plane; unfenced local emulations are forbidden."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Callable

from ..authority.admissions import AdmissionStatus, GateRefusal
from ..authority.bindings import api_generation_id, generation_request_id, local_session_id, room_session_id
from ..authority.runtime import (
    ApiGenerations,
    Archive,
    ChatPickParams,
    DeferredPick,
    Delete,
    DeleteFootprint,
    GenerationChain,
    GenerationPick,
    GenerationRow,
    HistoryWrite,
    Import,
    LocalSnapshot,
    MutationCommand,
    MutationOutcome,
    PinnedIdentity,
    PreparedMutation,
    RoomGenerations,
    SessionGone,
    SessionRuntimeRepository,
    SessionRuntimeState,
    Sidebar,
    StoredDeferredPick,
    parse_mutation,
)
from ..authority.vocabulary import OwnerRule
from ..core.canonical import canonical_json
from ..core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable, TransientStoreError
from ..core.identity import SessionId
from ._base import Context, UnsupportedRepository
from ._transport import quote
from .coordination_cp.chat_picks import ChatPickCommit
from .coordination_cp.deferred_acceptance import DeferredAcceptance
from .coordination_cp.runtime_state import RuntimeState
from .coordination_cp.relational_receipts import RelationalReceipts

__all__ = ["AuroraRuntime"]

_GENERATION_REQUIRED = frozenset({"delete", "rewind", "reset", "branch", "model", "compress"})
_KEEP_ALL_MESSAGES = 2_147_483_647


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise AuthorityRefusal("invalid_params", field=field)
    return value


def _derive(chain: GenerationChain) -> Callable[[int], str]:
    if isinstance(chain, ApiGenerations):
        return lambda n: str(api_generation_id(chain.session_id, n))
    if isinstance(chain, RoomGenerations):
        return lambda n: str(room_session_id(chain.identity, n))
    return lambda n: str(local_session_id(chain.profile_id, chain.principal_id, generation_request_id(chain.base_request_id, n)))


def _not_found(session_id: str) -> AuthorityRefusal:
    return AuthorityRefusal("not_found", field="session_id", detail=f"session {session_id} not found")


class _SessionRuntime(UnsupportedRepository):
    """``SessionRuntimeRepository`` backed by the control plane's ``/v1/runtime`` and ``/v1/sessions/{id}/mutate`` routes."""

    _name = "runtime"
    _protocol = SessionRuntimeRepository

    def __init__(self, ctx: Context, *, session_context: Context | None = None) -> None:
        super().__init__(ctx)
        self._session_ctx = session_context if session_context is not None else ctx

    # ── epochs ──

    def begin_epoch(self, *, instance_id: str) -> int:
        self._ctx.require_writable()
        if not isinstance(instance_id, str) or not instance_id or len(instance_id) > 1024:
            raise AuthorityRefusal("invalid_params")
        # Allocation fences the old owner permanently. As on SQLite, a foreign local
        # gateway reservation must refuse before the control plane sees a write.
        from gateway.runtime_ownership import canonical_home, held_by_this_process, runtime_lock_held_elsewhere

        home = canonical_home(self._ctx.scope.profile_dir)
        if (not held_by_this_process(home) and (home / "gateway.lock").exists()
                and runtime_lock_held_elsewhere(home)):
            raise AuthorityRefusal("ownership_conflict", field="runtime_epoch")
        if self._ctx.coordination_owner is not None:
            from ._runtime_physical import allocate

            return allocate(self._ctx, instance_id)
        out = self._ctx.transport.request("POST", "/v1/runtime/epochs", body={
            "profile_name": self._ctx.profile, "instance_id": instance_id, **self._ctx.runtime_fields(),
        })
        value = (out or {}).get("epoch")
        if type(value) is not int or value < 1:
            raise PermanentStoreError("aurora epoch allocation returned no positive integer epoch")
        return value

    def current_epoch(self) -> int | None:
        if self._ctx.coordination_owner is not None:
            from ._runtime_physical import observation

            return observation(self._ctx)["epoch"]
        out = self._ctx.transport.request("GET", "/v1/runtime/epochs/latest",
                                          query={"profile_name": self._ctx.profile, **self._ctx.runtime_fields()})
        value = (out or {}).get("epoch")
        if value is None:
            return None
        if type(value) is not int or value < 1:
            raise PermanentStoreError("aurora latest epoch returned an invalid epoch")
        return value

    def latest(self) -> int | None:
        """Alias for ``current_epoch``."""
        return self.current_epoch()

    def recover(self, *, epoch: int) -> int:
        """Delegate runtime boot recovery to ``POST /v1/runtime/recover``."""
        from ._admissions import AuroraAdmissions

        return AuroraAdmissions(self._ctx, read_context=self._session_ctx).recover(epoch=epoch)

    def _check_epoch(self, epoch: int) -> None:
        current = self.current_epoch()
        if current is None or current != epoch:
            raise AuthorityRefusal("stale_epoch", field="epoch")

    # ── fenced mutations ──

    def prepare_mutation(
        self,
        epoch: int,
        *,
        principal_id: str,
        session_id: str,
        request_id: str,
        expected_revision: int,
        command: MutationCommand,
        expected_generation: int | None = None,
        live_guard: GateRefusal | None = None,
    ) -> LocalSnapshot | MutationOutcome:
        from ._sessions import AuroraSessions

        _require_text(principal_id, "principal_id")
        _require_text(session_id, "session_id")
        _require_text(request_id, "request_id")
        if type(expected_revision) is not int or expected_revision < 0:
            raise AuthorityRefusal("invalid_params", field="expected_revision")
        parse_mutation(command.operation, command.payload())
        if command.operation in _GENERATION_REQUIRED and (
            type(expected_generation) is not int or expected_generation < 0
        ):
            raise AuthorityRefusal("invalid_params", field="expected_generation")
        self._check_epoch(epoch)
        record = AuroraSessions(self._session_ctx).get(SessionId(session_id))
        if record is None:
            raise _not_found(session_id)
        if record.runtime_revision != expected_revision:
            raise AuthorityRefusal("revision_conflict", field="expected_revision")
        if expected_generation is not None and record.runtime_generation != expected_generation:
            raise AuthorityRefusal("stale_generation", field="expected_generation")
        if live_guard is not None:
            raise live_guard.refusal()
        owner = self._ctx.coordination_owner or self._ctx.runtime_scope
        receipt = {}
        if owner is not None:
            raw = RelationalReceipts(self._ctx.transport, owner).read(session_id)
            if raw is not None:
                receipt = json.loads(raw)
        return LocalSnapshot(receipt=receipt, target=session_id, target_revision=record.runtime_revision)

    def mutate(
        self,
        epoch: int,
        *,
        principal_id: str,
        session_id: str,
        request_id: str,
        expected_revision: int,
        command: MutationCommand,
        expected_generation: int | None = None,
        live_guard: GateRefusal | None = None,
        history: HistoryWrite | None = None,
        prepared: PreparedMutation | None = None,
        media_root: str | None = None,
        owner: OwnerRule | None = None,
    ) -> MutationOutcome:
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(principal_id, "principal_id")
        _require_text(session_id, "session_id")
        _require_text(request_id, "request_id")
        if type(expected_revision) is not int or expected_revision < 0:
            raise AuthorityRefusal("invalid_params", field="expected_revision")
        payload = command.payload()
        parse_mutation(command.operation, payload)
        if command.operation in _GENERATION_REQUIRED and (
            type(expected_generation) is not int or expected_generation < 0
        ):
            raise AuthorityRefusal("invalid_params", field="expected_generation")
        if live_guard is not None:
            raise live_guard.refusal()

        if isinstance(command, Import):
            from ._maintenance import AuroraMaintenance

            self._check_epoch(epoch)
            imp = AuroraMaintenance(self._session_ctx).import_sessions(command.sessions)
            if not imp.ok:
                raise AuthorityRefusal("invalid_params", detail=str(imp.errors[0]) if imp.errors else "import rejected")
            return MutationOutcome(
                result={
                    "session_id": session_id,
                    "operation": "import",
                    "revision": expected_revision + 1,
                    "imported": imp.imported,
                    "skipped": imp.skipped,
                    "detached": imp.detached,
                    "imported_ids": list(imp.imported_ids),
                    "skipped_ids": list(imp.skipped_ids),
                },
                replayed=False,
                gone=None,
            )

        body: dict[str, Any] = {
            "epoch": epoch,
            "profile_name": ctx.profile, **ctx.runtime_fields(),
            "principal_id": principal_id,
            "request_id": request_id,
            "expected_revision": expected_revision,
            "operation": command.operation,
            "payload": payload,
        }
        if expected_generation is not None:
            body["expected_generation"] = expected_generation

        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/mutate",
            body=body,
            entity="session",
            entity_id=session_id,
            missing=lambda: _not_found(session_id),
        )
        result = dict(out or {})
        replayed = bool(result.get("replayed", False))
        gone: SessionGone | None = None
        if not replayed:
            if isinstance(command, Delete):
                deleted_ids = tuple(str(i) for i in (result.get("deleted_ids") or [session_id]))
                gone = SessionGone(session_ids=deleted_ids, reason="delete")
            elif (isinstance(command, Archive) and command.archived) or (
                isinstance(command, Sidebar) and command.archived is True
            ):
                gone = SessionGone(session_ids=(session_id,), reason="archive")
        return MutationOutcome(result=result, replayed=replayed, gone=gone)

    # ── deferred and chat picks ──

    def _raw_meta(self, session_id: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        from ._sessions import AuroraSessions

        found = AuroraSessions(self._session_ctx)._fetch(SessionId(session_id))
        if found is None:
            return None, {}
        raw = found[0]
        meta = raw.get("metadata")
        return raw, dict(meta) if isinstance(meta, dict) else {}

    def deferred_pick(self, session_id: str) -> StoredDeferredPick | None:
        raw, meta = self._raw_meta(session_id)
        if raw is None:
            return None
        stored = meta.get("_deferred_pick")
        if isinstance(stored, str) and stored.strip():
            try:
                parsed = json.loads(stored)
            except ValueError:
                return None
            return StoredDeferredPick(pick=parsed, stored=stored) if isinstance(parsed, dict) else None
        if isinstance(stored, dict):
            text = canonical_json(stored)
            return StoredDeferredPick(pick=stored, stored=text)
        return None

    def defer_model_pick(
        self, epoch: int, *, key: str, digest: str, session_id: str, pick: DeferredPick
    ) -> dict[str, Any]:
        ctx: Context = self._ctx
        ctx.require_writable()
        self._check_epoch(epoch)
        raw, _meta = self._raw_meta(session_id)
        if raw is None:
            raise _not_found(session_id)
        existing_slot = self.deferred_pick(session_id)
        slot: dict[str, Any] = dict(existing_slot.pick) if existing_slot is not None else {}
        if pick.operation == "reasoning":
            slot["reasoning"] = pick.payload.get("effort")
            if isinstance(slot.get("model_pick"), dict):
                slot["model_pick"] = {k: v for k, v in slot["model_pick"].items() if k != "reasoning"}
        else:
            slot["model_pick"] = dict(pick.payload)
            if pick.payload.get("reasoning") is not None:
                slot["reasoning"] = pick.payload["reasoning"]
        encoded = canonical_json(slot)
        sctx: Context = self._session_ctx
        sctx.transport.request(
            "PATCH", f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_deferred_pick": encoded}, **sctx.runtime_fields()},
            entity="session", entity_id=session_id,
        )
        receipt: dict[str, Any] = {
            "session_id": session_id,
            "operation": pick.operation,
            "status": "deferred",
            "revision": int(raw.get("runtime_revision") or 0),
            "execution_generation": int(raw.get("runtime_generation") or 0),
        }
        if pick.operation == "model":
            receipt["model"] = pick.shown if pick.shown is not None else pick.payload.get("model")
            if pick.payload.get("provider"):
                receipt["provider"] = pick.payload["provider"]
        else:
            receipt["effort"] = pick.payload.get("effort")
        return receipt

    def forget_deferred_pick(self, session_id: str, *, stored: str) -> None:
        self._ctx.require_writable()
        current = self.deferred_pick(session_id)
        if current is None or current.stored != stored:
            return
        sctx: Context = self._session_ctx
        sctx.transport.request(
            "PATCH", f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_deferred_pick": None}, **sctx.runtime_fields()},
            entity="session", entity_id=session_id,
        )

    def mark_deferred_pick_asked(self, session_id: str, *, stored: str, confirm: str) -> None:
        self._ctx.require_writable()
        current = self.deferred_pick(session_id)
        if current is None or current.stored != stored:
            return
        updated = {**dict(current.pick), "awaiting_confirm": confirm}
        sctx: Context = self._session_ctx
        sctx.transport.request(
            "PATCH", f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_deferred_pick": canonical_json(updated)}, **sctx.runtime_fields()},
            entity="session", entity_id=session_id,
        )

    def replace_deferred_pick(self, session_id: str, *, stored: str, pick: Mapping[str, Any]) -> str:
        self._ctx.require_writable()
        try:
            encoded = canonical_json(dict(pick))
        except (TypeError, ValueError) as exc:
            raise AuthorityRefusal("invalid_params", field="pick", detail=str(exc)) from exc
        current = self.deferred_pick(session_id)
        if current is not None and current.stored == stored:
            sctx: Context = self._session_ctx
            sctx.transport.request(
                "PATCH", f"/v1/sessions/{quote(session_id)}",
                body={"metadata": {"_deferred_pick": encoded}, **sctx.runtime_fields()},
                entity="session", entity_id=session_id,
            )
        return encoded

    def prepare_chat_pick(
        self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams
    ) -> dict[str, Any] | SessionRuntimeState:
        from ._sessions import AuroraSessions

        self._check_epoch(epoch)
        record = AuroraSessions(self._session_ctx).get(SessionId(session_id))
        if record is None:
            raise _not_found(session_id)
        if record.runtime_revision != params.expected_revision:
            raise AuthorityRefusal("revision_conflict", field="expected_revision")
        if record.runtime_generation != params.expected_generation:
            raise AuthorityRefusal("stale_generation", field="expected_generation")
        return SessionRuntimeState(revision=record.runtime_revision, generation=record.runtime_generation)

    def commit_chat_pick(
        self, epoch: int, *, key: str, digest: str, session_id: str, params: ChatPickParams, result: Mapping[str, Any]
    ) -> dict[str, Any]:
        del digest
        ctx: Context = self._ctx
        ctx.require_writable()
        _require_text(key, "key")
        _require_text(session_id, "session_id")
        _require_text(params.request_id, "request_id")
        parse_mutation(params.operation, params.payload)
        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/mutate",
            body={
                "epoch": epoch,
                "profile_name": ctx.profile, **ctx.runtime_fields(),
                "principal_id": key,
                "request_id": params.request_id,
                "expected_revision": params.expected_revision,
                "expected_generation": params.expected_generation,
                "operation": params.operation,
                "payload": dict(params.payload),
            },
            entity="session",
            entity_id=session_id,
            missing=lambda: _not_found(session_id),
        )
        new_rev = (out or {}).get("revision")
        if type(new_rev) is not int:
            raise PermanentStoreError(f"aurora commit_chat_pick on {session_id!r}: missing integer revision")
        committed: dict[str, Any] = {**dict(result), "revision": new_rev}
        new_gen = (out or {}).get("execution_generation")
        if type(new_gen) is int:
            committed["execution_generation"] = new_gen
        return committed

    def commit_refreshed_policy(
        self, epoch: int, *, session_id: str, old: Mapping[str, Any], new: Mapping[str, Any], generation: int
    ) -> int:
        from ._admissions import AuroraAdmissions
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        sctx: Context = self._session_ctx
        ctx.require_writable()
        self._check_epoch(epoch)
        raw, meta = self._raw_meta(session_id)
        if raw is None:
            raise _not_found(session_id)
        if AuroraAdmissions(ctx, read_context=sctx).has_pending(session_ids=(session_id,)):
            raise AuthorityRefusal("session_busy", field="session_id")
        stored_policy = meta.get("_frozen_policy")
        if isinstance(stored_policy, Mapping) and dict(stored_policy) != dict(old):
            raise AuthorityRefusal("revision_conflict", field="old")
        record = AuroraSessions(sctx).get(SessionId(session_id))
        if record is None:
            raise _not_found(session_id)
        if record.runtime_generation != generation:
            raise AuthorityRefusal("revision_conflict", field="generation")
        try:
            out = ctx.transport.request(
                "POST",
                f"/v1/sessions/{quote(session_id)}/mutate",
                body={
                    "epoch": epoch,
                    "profile_name": ctx.profile, **ctx.runtime_fields(),
                    "principal_id": "aurora-policy-refresh",
                    "request_id": f"policy-refresh:{generation}:{uuid.uuid4().hex}",
                    "expected_revision": record.runtime_revision,
                    "expected_generation": generation,
                    "operation": "compress",
                    "payload": {"keep_last": _KEEP_ALL_MESSAGES},
                },
                entity="session",
                entity_id=session_id,
                missing=lambda: _not_found(session_id),
            )
        except AuthorityRefusal as exc:
            if exc.reason == "stale_generation":
                raise AuthorityRefusal("revision_conflict", field="generation", detail=exc.detail) from exc
            raise
        new_gen = (out or {}).get("execution_generation")
        if type(new_gen) is not int:
            raise PermanentStoreError(f"aurora commit_refreshed_policy on {session_id!r}: missing integer generation")
        sctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_frozen_policy": dict(new)}, **sctx.runtime_fields()},
            entity="session",
            entity_id=session_id,
        )
        return new_gen

    def policy_picks(self, session_id: str) -> set[str]:
        raw, meta = self._raw_meta(session_id)
        if raw is None:
            return set()
        picks = meta.get("policy_picks")
        if isinstance(picks, list):
            return {str(p) for p in picks if isinstance(p, str)}
        return set()

    # ── viewer closes ──

    def store_viewer_close(self, epoch: int, *, session_id: str, record: str) -> None:
        self._ctx.require_writable()
        self._check_epoch(epoch)
        sctx: Context = self._session_ctx
        sctx.transport.request(
            "PATCH", f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_viewer_close": record}, **sctx.runtime_fields()},
            entity="session", entity_id=session_id,
        )

    def forget_viewer_close(self, epoch: int, *, session_id: str, record: str) -> bool:
        self._ctx.require_writable()
        self._check_epoch(epoch)
        current = self.viewer_close(session_id)
        if current != record:
            return False
        sctx: Context = self._session_ctx
        sctx.transport.request(
            "PATCH", f"/v1/sessions/{quote(session_id)}",
            body={"metadata": {"_viewer_close": None}, **sctx.runtime_fields()},
            entity="session", entity_id=session_id,
        )
        return True

    def forget_finished_viewer_closes(self, epoch: int) -> int:
        from ._admissions import AuroraAdmissions
        from ._sessions import AuroraSessions

        self._ctx.require_writable()
        try:
            self._check_epoch(epoch)
            closes = self.viewer_closes()
        except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
            exc.coordination_retry_safe = True
            raise
        except AuthorityRefusal as exc:
            if exc.reason in {'storage_unavailable', 'revision_conflict'}:
                exc.coordination_retry_safe = True
            raise
        if not closes:
            return 0
        sessions = AuroraSessions(self._session_ctx)
        admissions = AuroraAdmissions(self._ctx, read_context=self._session_ctx)
        removed = 0
        for sid, rec in closes:
            row = sessions.get(SessionId(sid))
            if row is None or row.ended_at is None or row.end_reason == "compression":
                continue
            if admissions.ledger_busy(sid, sid):
                continue
            if self.forget_viewer_close(epoch, session_id=sid, record=rec):
                removed += 1
        return removed

    def viewer_close(self, session_id: str) -> str | None:
        raw, meta = self._raw_meta(session_id)
        if raw is None:
            return None
        val = meta.get("_viewer_close")
        return val if isinstance(val, str) else None

    def viewer_closes(self) -> list[tuple[str, str]]:
        sctx: Context = self._session_ctx
        out = sctx.transport.request(
            "GET", "/v1/sessions",
            query={
                "profile_name": sctx.profile, "archived": "include", "include_hidden": "true",
                "include_children": "true", "include_subagents": "true", "limit": 500,
                **sctx.runtime_fields(),
            },
        )
        closes: list[tuple[str, str]] = []
        for row in (out or {}).get("sessions") or ():
            if not isinstance(row, dict) or "id" not in row:
                continue
            meta = row.get("metadata")
            if isinstance(meta, dict) and isinstance(meta.get("_viewer_close"), str):
                closes.append((str(row["id"]), meta["_viewer_close"]))
        closes.sort()
        return closes

    # ── ledger-gated ends ──

    def end_unless_ledger_busy(self, session_id: str, *, session_key: str | None, end_reason: str) -> bool:
        from ._admissions import AuroraAdmissions
        from ._runtime_physical import lifecycle
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        sctx: Context = self._session_ctx
        ctx.require_writable()
        admissions = AuroraAdmissions(ctx, read_context=sctx)
        if admissions.ledger_busy(session_id, session_key or session_id):
            return False
        row = AuroraSessions(sctx).get(SessionId(session_id))
        if row is None:
            return False
        if row.ended_at is not None:
            return True
        out = lifecycle(sctx, session_id, {"operation": "end", "end_reason": end_reason})
        return bool((out or {}).get("updated"))

    def end_after_settlement(
        self, epoch: int, *, session_id: str, admission_id: str, generation: int, admission_epoch: int, reason: str
    ) -> bool:
        from ._admissions import AuroraAdmissions
        from ._runtime_physical import lifecycle
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        sctx: Context = self._session_ctx
        ctx.require_writable()
        if self.current_epoch() != epoch:
            return False
        row = AuroraSessions(sctx).get(SessionId(session_id))
        if row is None or row.ended_at is not None or row.runtime_generation != generation:
            return False
        admissions = AuroraAdmissions(ctx, read_context=sctx)
        adm = admissions.get(admission_id=admission_id)
        if (
            adm is None
            or adm.status is not AdmissionStatus.TERMINAL
            or adm.target_session_id != session_id
            or adm.generation != generation
            or adm.owner_epoch != admission_epoch
        ):
            return False
        if admissions.has_pending(session_ids=(session_id,)):
            return False
        out = lifecycle(sctx, session_id, {"operation": "end", "end_reason": reason})
        return bool((out or {}).get("updated"))

    # ── reads ──

    def has_mutation_receipt(self, principal_id: str, session_id: str, request_id: str) -> bool:
        return False

    def retired_session(self, session_id: str) -> bool:
        return False

    def first_generation(
        self, chain: GenerationChain, *, pinned: PinnedIdentity | None = None, start: int = 0
    ) -> GenerationPick:
        from ._sessions import AuroraSessions

        sid = _derive(chain)(start)
        row = AuroraSessions(self._session_ctx).get(SessionId(sid))
        return GenerationPick(
            generation=start,
            session_id=sid,
            row=None if row is None else GenerationRow(title=row.title, source=row.source, archived=row.archived),
        )

    def expiring_retirements(self, session_ids: Sequence[str]) -> set[str]:
        return set()

    def pending_ledger_status(self, session_key: str) -> str | None:
        from ._admissions import AuroraAdmissions

        pending = AuroraAdmissions(self._ctx, read_context=self._session_ctx).list(
            session_id=session_key, pending_only=True
        )
        for row in pending:
            if row.status is not AdmissionStatus.TERMINAL:
                return row.status.value
        return None

    def delete_footprint(self, session_id: SessionId, owner: OwnerRule | None) -> DeleteFootprint:
        from ._sessions import AuroraSessions

        sctx: Context = self._session_ctx
        sessions = AuroraSessions(sctx)
        found = sessions._fetch(session_id)
        if found is None:
            return DeleteFootprint(targets=(session_id,), children=())
        lineage = list(found[1])
        ordered_targets = [session_id] + sorted(s for s in lineage if s != session_id)
        target_set = set(ordered_targets)
        children: list[SessionId] = []
        seen_children: set[SessionId] = set()
        for tid in ordered_targets:
            page = sctx.transport.request(
                "GET", "/v1/sessions",
                query={
                    "profile_name": sctx.profile, "parent_session_id": str(tid),
                    "archived": "include", "include_hidden": "true",
                    "include_children": "true", "include_subagents": "true", "limit": 500,
                    **sctx.runtime_fields(),
                },
            )
            for crow in (page or {}).get("sessions") or ():
                if not isinstance(crow, dict) or "id" not in crow:
                    continue
                cid = SessionId(str(crow["id"]))
                if cid not in target_set and cid not in seen_children:
                    seen_children.add(cid)
                    children.append(cid)
        return DeleteFootprint(targets=tuple(ordered_targets), children=tuple(children))


class AuroraRuntime(ChatPickCommit, DeferredAcceptance, RuntimeState, _SessionRuntime):
    """Public runtime: physical raw coordination state and typed remote session operations."""
