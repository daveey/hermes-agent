"""Transcript rows over the control plane's ``/v1/sessions/{id}/messages`` routes."""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import contextmanager
from typing import Any, ContextManager, Iterator, Mapping, Optional, Sequence

from ..conversation.messages import (
    AnchoredView,
    AnchoredWindow,
    BatchAppendResult,
    CompactionResult,
    CompressionCooldown,
    ConversationMessage,
    ConversationPeer,
    ConversationRequest,
    ConversationRevision,
    CooldownSnapshot,
    DelegationDelivery,
    HeldCoverage,
    HeldMessage,
    MessageRecord,
    MessageRepository,
    NewMessage,
    PromptPage,
    PrUrlHit,
    PrunedRowChange,
    PruneRewriteResult,
    Reaction,
    ReadCheck,
    ReplaceMode,
    ReplaceResult,
    ResumeConversations,
    ResumeTooLarge,
    RowDisposition,
    RowOutcome,
    RowStamp,
    SessionEvent,
    SessionTimeline,
    TranscriptRead,
    TranscriptRow,
    TranscriptView,
    UnseenReaction,
    Watermark,
)
from ..core.conventions import RowVisibility
from ..core.errors import AuthorityRefusal, CapabilityUnsupported, Conflict, PermanentStoreError, PersistenceError, SessionRowMissing, TurnLeaseLost
from ..core.identity import JsonValue, MessageId, SessionId
from ._base import Context, UnsupportedRepository
from ._codec import (
    compact_message_item,
    conversation_message,
    dedupe_display_rows,
    is_active,
    message_body,
    row_snapshot,
    session_event,
    timeline_entry,
    transcript_row,
)
from ._sessions import AuroraSessions
from ._message_addressed import AuroraAddressedMessages
from ._notices import AuroraNotices
from ._submission_events import AuroraSubmissionEvents
from ._transport import quote

__all__ = ["AuroraMessages"]

logger = logging.getLogger(__name__)
_PAGE = 500


def _to_message_record(row: TranscriptRow) -> MessageRecord:
    return MessageRecord(
        id=row.id,
        role=row.role,
        content=row.content,
        timestamp=row.timestamp,
        tool_calls=tuple(row.tool_calls) if isinstance(row.tool_calls, list) else (),
        tool_name=row.tool_name,
        tool_call_id=row.tool_call_id,
        display_kind=row.display_kind,
        compressed_summary=row.compressed_summary,
        visibility=row.visibility,
        api_content=row.api_content,
        display_metadata=row.display_metadata,
        platform_message_id=row.platform_message_id,
        observed=row.observed,
        effect_disposition=row.effect_disposition,
        finish_reason=row.finish_reason,
        reasoning=row.reasoning,
        reasoning_content=row.reasoning_content,
        reasoning_details=row.reasoning_details,
        codex_reasoning_items=row.codex_reasoning_items,
        codex_message_items=row.codex_message_items,
        message_uid=row.message_uid,
    )


class AuroraMessages(AuroraAddressedMessages, AuroraSubmissionEvents, AuroraNotices, UnsupportedRepository):
    _name = "messages"
    _protocol = MessageRepository

    def original_messages(self):
        if self._ctx.coordination_owner is None:
            raise CapabilityUnsupported("aurora:original-messages")
        from .coordination_cp.transcript_reads import TranscriptCut

        # Owner-wide cut verifies message readiness and retained sequence even
        # when no sessions remain. Never infer completeness from an empty
        # hydrated catalogue or invent a canonical session ID to select it.
        return tuple(TranscriptCut(self._ctx, None).rows)

    # ── internal helpers ──

    def _get(self, session_id: SessionId, params: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """``(rows, has_more)`` of one page; ``([], False)`` when the session does not resolve in this profile."""
        ctx: Context = self._ctx
        out = ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/messages",
            query={"profile_name": ctx.profile, "channel": "all", **params},
            entity_id=str(session_id),
        )
        if not out or out.get("session_found") is False:
            return [], False
        rows = [m for m in (out.get("messages") or ()) if isinstance(m, dict)]
        return rows, bool(out.get("has_more"))

    def _post_message(
        self,
        session_id: SessionId,
        message: NewMessage,
        *,
        turn_lease_holder: Optional[str] = None,
        turn_lease_ttl_seconds: float = 300.0,
    ) -> dict[str, Any]:
        ctx: Context = self._ctx
        if turn_lease_holder:
            ctx.sync_pending_turn_lease(
                session_id,
                holder=turn_lease_holder,
                ttl_seconds=turn_lease_ttl_seconds,
            )
        body = message_body(
            message,
            ctx.profile,
            turn_lease_holder=turn_lease_holder,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds if turn_lease_holder else None,
        )
        try:
            out = ctx.transport.request(
                "POST",
                f"/v1/sessions/{quote(session_id)}/messages",
                body=body,
                entity_id=str(session_id),
                missing=lambda: SessionRowMissing(session_id),
            )
        except AuthorityRefusal as exc:
            if turn_lease_holder and exc.reason == "turn_lease_lost":
                raise TurnLeaseLost(session_id, exc.detail) from exc
            raise
        except Conflict as exc:
            if turn_lease_holder:
                raise TurnLeaseLost(session_id, str(exc)) from exc
            raise
        stored = out.get("message") if out else None
        if not isinstance(stored, dict) or stored.get("id") is None:
            raise PermanentStoreError(f"aurora append to {session_id!r}: no message id in the answer")
        return stored

    def _archive_active_via_mutate(self, session_id: SessionId, *, keep_last: int = 0) -> None:
        from ._runtime import AuroraRuntime

        ctx: Context = self._ctx
        rec = AuroraSessions(ctx).get(session_id)
        if rec is None:
            return
        epoch = AuroraRuntime(ctx).current_epoch()
        ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/mutate",
            body={
                "epoch": epoch,
                "profile_name": ctx.profile,
                **ctx.runtime_fields(),
                "principal_id": "aurora-messages",
                "request_id": f"cmp_{uuid.uuid4().hex}",
                "expected_revision": rec.runtime_revision,
                "expected_generation": rec.runtime_generation,
                "operation": "compress",
                "payload": {"keep_last": keep_last},
            },
            entity="session",
            entity_id=str(session_id),
        )

    # ── writes ──

    def append(
        self,
        session_id: SessionId,
        message: NewMessage,
        *,
        turn_lease_holder: Optional[str] = None,
        turn_lease_ttl_seconds: float = 300.0,
    ) -> MessageId:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_rows import append
            return append(ctx, session_id, message, turn_lease_holder=turn_lease_holder,
                          turn_lease_ttl_seconds=turn_lease_ttl_seconds)
        if not AuroraSessions(ctx).owns_session(session_id):
            raise SessionRowMissing(session_id)
        stored = self._post_message(
            session_id,
            message,
            turn_lease_holder=turn_lease_holder,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds,
        )
        return MessageId(int(stored["id"]))

    def append_batch(
        self,
        session_id: SessionId,
        messages: Sequence[NewMessage],
        *,
        turn_lease_holder: Optional[str] = None,
        chunk_rows: Optional[int] = None,
        turn_lease_ttl_seconds: float = 300.0,
    ) -> BatchAppendResult:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_batch import append_batch
            return append_batch(ctx, session_id, messages, turn_lease_holder=turn_lease_holder,
                                chunk_rows=chunk_rows, turn_lease_ttl_seconds=turn_lease_ttl_seconds)
        if not messages:
            return BatchAppendResult(outcomes=())
        if not AuroraSessions(ctx).owns_session(session_id):
            raise SessionRowMissing(session_id)

        outcomes: list[RowOutcome] = []
        now = time.time()
        for msg in messages:
            uid = msg.message_uid or f"msg_{uuid.uuid4().hex}"
            ts = msg.timestamp if msg.timestamp is not None else now
            to_write = (
                msg
                if msg.message_uid and msg.timestamp is not None
                else NewMessage(
                    role=msg.role,
                    content=msg.content,
                    timestamp=ts,
                    tool_calls=msg.tool_calls,
                    tool_name=msg.tool_name,
                    tool_call_id=msg.tool_call_id,
                    display_kind=msg.display_kind,
                    compressed_summary=msg.compressed_summary,
                    api_content=msg.api_content,
                    display_metadata=msg.display_metadata,
                    platform_message_id=msg.platform_message_id,
                    observed=msg.observed,
                    effect_disposition=msg.effect_disposition,
                    finish_reason=msg.finish_reason,
                    reasoning=msg.reasoning,
                    reasoning_content=msg.reasoning_content,
                    reasoning_details=msg.reasoning_details,
                    codex_reasoning_items=msg.codex_reasoning_items,
                    codex_message_items=msg.codex_message_items,
                    message_uid=uid,
                    absorbed_message_uids=msg.absorbed_message_uids,
                    tool_call_uids=msg.tool_call_uids,
                    tool_call_uid=msg.tool_call_uid,
                    token_count=msg.token_count,
                )
            )
            stored = self._post_message(
                session_id,
                to_write,
                turn_lease_holder=turn_lease_holder,
                turn_lease_ttl_seconds=turn_lease_ttl_seconds,
            )
            mid = MessageId(int(stored["id"]))
            stored_uid = str(stored.get("message_uid") or uid)
            outcomes.append(
                RowOutcome(
                    id=mid,
                    disposition=RowDisposition.APPENDED,
                    timestamp=float(ts),
                    db_row_snapshot=row_snapshot(to_write.role, to_write.content, stored_uid),
                    message_uid=stored_uid,
                    tool_call_uids=to_write.tool_call_uids,
                    tool_call_uid=to_write.tool_call_uid,
                )
            )
        return BatchAppendResult(outcomes=tuple(outcomes))

    def append_delegation_delivery(self, session_id: SessionId, delivery: DelegationDelivery) -> MessageId:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_detached import append
            kind = 'hidden' if delivery.metadata.get('presentation_suppressed') else 'async_delegation_complete'
            return append(ctx,session_id,delivery.content,kind,delivery.metadata,delegation=True)
        if not AuroraSessions(ctx).owns_session(session_id):
            raise SessionRowMissing(session_id)
        existing = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL, include_lineage=True))
        for row in existing:
            dm = row.display_metadata or {}
            if (dm.get("delegation_id"), dm.get("delivery_notice", "")) == delivery.identity:
                return row.id
        kind = "hidden" if delivery.metadata.get("presentation_suppressed") else "async_delegation_complete"
        return self.append(
            session_id,
            NewMessage(
                role="user",
                content=delivery.content,
                display_kind=kind,
                display_metadata=dict(delivery.metadata),
            ),
        )

    def append_completion_note(
        self,
        session_id: SessionId,
        admission_id: str,
        content: str,
        display_kind: str,
        metadata: Mapping[str, JsonValue],
    ) -> MessageId:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_detached import append
            return append(ctx,session_id,content,display_kind,{**metadata,'completion_admission':admission_id})
        if not AuroraSessions(ctx).owns_session(session_id):
            raise SessionRowMissing(session_id)
        existing = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL, include_lineage=True))
        for row in existing:
            dm = row.display_metadata or {}
            if dm.get("completion_admission") == admission_id:
                return row.id
        merged_meta = {**dict(metadata), "completion_admission": admission_id}
        return self.append(
            session_id,
            NewMessage(role="user", content=content, display_kind=display_kind, display_metadata=merged_meta),
        )

    def append_claimed_completion_note(
        self, session_id, admission_id, content, display_kind, metadata, *, epoch, generation, claimed_session_id,
    ):
        """Explicit runtime note dispatch; exact append_completion_note stays strict."""
        self._ctx.require_writable()
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.typed_legacy_runtime import append, observe

            if observe(self._ctx, session_id) is not None:
                return append(self._ctx, session_id, admission_id, content, display_kind, metadata,
                              epoch=epoch, generation=generation, claimed_session_id=claimed_session_id)
        return self.append_completion_note(session_id, admission_id, content, display_kind, metadata)

    def replace_transcript(
        self,
        session_id: SessionId,
        messages: Sequence[NewMessage],
        mode: ReplaceMode,
        *,
        reject_active_turn_lease: bool = False,
    ) -> ReplaceResult:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_rows import replace
            return replace(ctx, session_id, messages, mode,
                           reject_active_turn_lease=reject_active_turn_lease)
        if not AuroraSessions(ctx).owns_session(session_id):
            raise SessionRowMissing(session_id)
        existing = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE))
        if existing:
            self._archive_active_via_mutate(session_id, keep_last=0)
        batch = self.append_batch(session_id, messages)
        return ReplaceResult(
            rows=tuple(
                RowStamp(
                    id=o.id,
                    timestamp=o.timestamp,
                    db_row_snapshot=o.db_row_snapshot,
                    message_uid=o.message_uid or "",
                    tool_call_uids=o.tool_call_uids,
                    tool_call_uid=o.tool_call_uid,
                )
                for o in batch.outcomes
            )
        )

    def clear_transcript(self, session_id: SessionId) -> None:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript import clear
            clear(ctx, session_id)
            return
        if not AuroraSessions(ctx).owns_session(session_id):
            return
        if self.active_watermark(session_id).last_active is not None:
            self._archive_active_via_mutate(session_id, keep_last=0)

    @staticmethod
    def _stamp_message_for_write(msg: NewMessage, now: float) -> tuple[NewMessage, str, float]:
        uid = msg.message_uid or f"msg_{uuid.uuid4().hex}"
        ts = float(msg.timestamp) if msg.timestamp is not None else now
        if msg.message_uid and msg.timestamp is not None:
            return msg, uid, ts
        stamped = NewMessage(
            role=msg.role,
            content=msg.content,
            timestamp=ts,
            tool_calls=msg.tool_calls,
            tool_name=msg.tool_name,
            tool_call_id=msg.tool_call_id,
            display_kind=msg.display_kind,
            compressed_summary=msg.compressed_summary,
            api_content=msg.api_content,
            display_metadata=msg.display_metadata,
            platform_message_id=msg.platform_message_id,
            observed=msg.observed,
            effect_disposition=msg.effect_disposition,
            finish_reason=msg.finish_reason,
            reasoning=msg.reasoning,
            reasoning_content=msg.reasoning_content,
            reasoning_details=msg.reasoning_details,
            codex_reasoning_items=msg.codex_reasoning_items,
            codex_message_items=msg.codex_message_items,
            message_uid=uid,
            absorbed_message_uids=msg.absorbed_message_uids,
            tool_call_uids=msg.tool_call_uids,
            tool_call_uid=msg.tool_call_uid,
            token_count=msg.token_count,
            repair_target=msg.repair_target,
        )
        return stamped, uid, ts

    @staticmethod
    def _collect_rewind_ids(
        carried: Sequence[HeldMessage], replacement: Sequence[NewMessage]
    ) -> list[int]:
        rewind_set: set[int] = set()
        for held in carried:
            if held.row_id is not None:
                rewind_set.add(int(held.row_id))
            for aid in held.absorbed_row_ids:
                rewind_set.add(int(aid))
        for msg in replacement:
            if msg.repair_target is not None:
                rewind_set.add(int(msg.repair_target))
        return sorted(rewind_set)

    def compact(
        self,
        session_id: SessionId,
        replacement: Sequence[NewMessage],
        *,
        watermark: Optional[Watermark] = None,
        carried_tail_count: int = 0,
        lock_holder: Optional[str] = None,
        model_config_patch: Optional[Mapping[str, JsonValue]] = None,
        carried: Sequence[HeldMessage] = (),
        coverage: Optional[HeldCoverage] = None,
        held_for_cas: Optional[Sequence[HeldMessage]] = None,
    ) -> CompactionResult:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_compact import compact
            return compact(ctx, session_id, replacement, watermark=watermark,
                           carried_tail_count=carried_tail_count, lock_holder=lock_holder,
                           model_config_patch=model_config_patch, carried=carried,
                           coverage=coverage, held_for_cas=held_for_cas)
        del lock_holder, held_for_cas
        now = time.time()
        prepared = [self._stamp_message_for_write(msg, now) for msg in replacement]
        body: dict[str, Any] = {
            "compacted_messages": [compact_message_item(msg, ctx.profile) for msg, _uid, _ts in prepared],
            "tail_count": max(0, int(carried_tail_count)),
            "rewind_ids": self._collect_rewind_ids(carried, replacement),
            "profile_name": ctx.profile,
        }
        if watermark is not None and watermark.last_active is not None:
            body["watermark"] = int(watermark.last_active)
        if coverage is not None:
            body["covered_ids"] = [int(cid) for cid in coverage.covered_ids]
        if model_config_patch is not None:
            body["model_config_patch"] = dict(model_config_patch)

        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/compact",
            body=body,
            entity="session",
            entity_id=str(session_id),
            missing=lambda: SessionRowMissing(session_id),
        )
        raw_ids = (out or {}).get("message_ids")
        message_ids = [int(mid) for mid in raw_ids] if isinstance(raw_ids, list) else []
        if len(message_ids) != len(prepared):
            raise PermanentStoreError(
                f"aurora compact on {session_id!r}: expected {len(prepared)} message_ids, got {len(message_ids)}"
            )
        stamps = tuple(
            RowStamp(
                id=MessageId(mid),
                timestamp=ts,
                db_row_snapshot=row_snapshot(msg.role, msg.content, uid),
                message_uid=uid,
                tool_call_uids=msg.tool_call_uids,
                tool_call_uid=msg.tool_call_uid,
            )
            for mid, (msg, uid, ts) in zip(message_ids, prepared)
        )
        inserted = (out or {}).get("inserted")
        active_count = int(inserted) if isinstance(inserted, int) and not isinstance(inserted, bool) else len(stamps)
        return CompactionResult(active_count=active_count, rows=stamps)

    def rewrite_pruned_rows(
        self,
        session_id: SessionId,
        changes: Sequence[PrunedRowChange],
        *,
        model_config_patch: Optional[Mapping[str, JsonValue]] = None,
        turn_lease_holder: Optional[str] = None,
        turn_lease_ttl_seconds: float = 300.0,
    ) -> PruneRewriteResult:
        ctx: Context = self._ctx
        ctx.require_writable()
        if ctx.coordination_owner is not None:
            from .coordination_cp.transcript_prune import rewrite
            return rewrite(ctx,session_id,changes,model_config_patch=model_config_patch,
                           turn_lease_holder=turn_lease_holder,turn_lease_ttl_seconds=turn_lease_ttl_seconds)
        if model_config_patch:
            AuroraSessions(ctx).patch_model_config(session_id, model_config_patch)
        # Control plane transcripts are append-only; leave stored rows intact and report 0 rewritten.
        return PruneRewriteResult(rewritten=0, snapshots=tuple(None for _ in changes))

    def rewritten_held_row_ids(self, session_id: SessionId, held: Sequence[HeldMessage]) -> tuple[MessageId, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_prune import rewritten
            return rewritten(self._ctx,session_id,held)
        return ()

    def record_compression_cooldown(self, session_id: SessionId, until: float, error: Optional[str] = None) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_cooldown import change
            return change(self._ctx, session_id, 'record', until, error)
        try:
            self._ctx.require_writable()
            values: dict[str, Any] = {"compression_failure_cooldown_until": float(until)}
            if error is not None:
                values["compression_failure_error"] = error
            self._ctx.transport.request(
                "PATCH",
                f"/v1/sessions/{quote(session_id)}/compression-state",
                body={"values": values, "merge_max": ["compression_failure_cooldown_until"]},
                entity="session",
                entity_id=str(session_id),
            )
        except PersistenceError:
            logger.warning("Failed to record compression cooldown for %s", session_id, exc_info=True)

    def clear_compression_cooldown(self, session_id: SessionId) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_cooldown import change
            return change(self._ctx, session_id, 'clear')
        try:
            self._ctx.require_writable()
            self._ctx.transport.request(
                "PATCH",
                f"/v1/sessions/{quote(session_id)}/compression-state",
                body={
                    "values": {
                        "compression_failure_cooldown_until": None,
                        "compression_failure_error": None,
                    },
                    "merge_max": [],
                },
                entity="session",
                entity_id=str(session_id),
            )
        except PersistenceError:
            logger.warning("Failed to clear compression cooldown for %s", session_id, exc_info=True)

    def restore_compression_cooldown(self, session_id: SessionId, snapshot: CooldownSnapshot) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_cooldown import restore
            return restore(self._ctx, session_id, snapshot)
        self._ctx.require_writable()
        if not snapshot.present:
            return
        self._ctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}/compression-state",
            body={
                "values": {
                    "compression_failure_cooldown_until": snapshot.until,
                    "compression_failure_error": snapshot.error,
                },
                "merge_max": [],
            },
            entity="session",
            entity_id=str(session_id),
        )

    def set_reaction(
        self,
        session_id: SessionId,
        message_id: MessageId,
        emoji: Optional[str],
        *,
        author: str,
    ) -> Optional[tuple[Reaction, ...]]:
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from .coordination_cp.reactions import set_reaction
            return set_reaction(ctx,session_id,message_id,emoji,author)
        ctx.require_writable()
        if not session_id or message_id is None:
            return None
        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/messages/{int(message_id)}/reactions",
            body={
                "emoji": emoji,
                "author": author,
                "profile_name": ctx.profile,
            },
            entity="session",
            entity_id=str(session_id),
        )
        if not out or not out.get("found"):
            return None
        raw = out.get("reactions")
        if not isinstance(raw, list):
            return ()
        return tuple(
            Reaction(
                emoji=r.get("emoji"),
                author=r.get("author"),
                at=float(r.get("at") or 0.0),
                seen=bool(r.get("seen")),
            )
            for r in raw
            if isinstance(r, dict)
        )

    def take_unseen_reactions(
        self,
        session_id: SessionId,
        *,
        author: str = "user",
    ) -> tuple[UnseenReaction, ...]:
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from .coordination_cp.reactions import take_unseen
            return take_unseen(ctx,session_id,author)
        ctx.require_writable()
        if not session_id:
            return ()
        out = ctx.transport.request(
            "POST",
            f"/v1/sessions/{quote(session_id)}/messages/reactions/take-unseen",
            body={
                "author": author,
                "profile_name": ctx.profile,
            },
            entity="session",
            entity_id=str(session_id),
        )
        raw = (out or {}).get("reactions")
        if not isinstance(raw, list):
            return ()
        return tuple(
            UnseenReaction(
                row_id=MessageId(int(p["row_id"])),
                role=str(p.get("role") or ""),
                emoji=str(p.get("emoji") or ""),
                text=str(p.get("text") or ""),
            )
            for p in raw
            if isinstance(p, dict) and p.get("row_id") is not None
        )

    # ── reads ──

    def _read_display_transcript(
        self,
        session_id: SessionId,
        ancestors: str,
        latest: bool,
        want: Optional[int],
        skip: int,
    ) -> tuple[TranscriptRow, ...]:
        all_raw: list[dict[str, Any]] = []
        cursor = 0
        while True:
            page, more = self._get(
                session_id,
                {
                    "after_id": cursor,
                    "limit": _PAGE,
                    "include_ancestors": ancestors,
                    "include_compacted": "true",
                },
            )
            for raw in page:
                cursor = max(cursor, int(raw["id"]))
                all_raw.append(raw)
            if not more or not page:
                break
        deduped = dedupe_display_rows([transcript_row(raw, str(session_id)) for raw in all_raw])
        if latest:
            if skip:
                deduped = deduped[:-skip] if skip < len(deduped) else ()
            return deduped[-want:] if want is not None else deduped
        if skip:
            deduped = deduped[skip:]
        return deduped[:want] if want is not None else deduped

    def _collect_latest_rows(
        self,
        session_id: SessionId,
        ancestors: str,
        keep: Any,
        want: Optional[int],
        skip: int,
        extra_params: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        # Newest first from the server, filtered here; the answer is chronological.
        collected: list[dict[str, Any]] = []
        offset = 0
        size = _PAGE if want is None or skip else max(1, min(_PAGE, want))
        extra = extra_params or {}
        while True:
            page, _ = self._get(
                session_id,
                {"order": "latest", "limit": size, "offset": offset, "include_ancestors": ancestors, **extra},
            )
            for raw in reversed(page):
                if not keep(raw):
                    continue
                if skip:
                    skip -= 1
                else:
                    collected.append(raw)
            if (want is not None and len(collected) >= want) or len(page) < size:
                break
            offset += size
        return collected[:want][::-1]

    def _collect_forward_rows(
        self,
        session_id: SessionId,
        ancestors: str,
        keep: Any,
        cursor: int,
        want: Optional[int],
        skip: int,
        extra_params: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        size = _PAGE if want is None or skip else max(1, min(_PAGE, want))
        extra = extra_params or {}
        while True:
            page, more = self._get(
                session_id,
                {"after_id": cursor, "limit": size, "include_ancestors": ancestors, **extra},
            )
            for raw in page:
                cursor = max(cursor, int(raw["id"]))
                if not keep(raw):
                    continue
                if skip:
                    skip -= 1
                else:
                    collected.append(raw)
            if (want is not None and len(collected) >= want) or not more or not page:
                break
        return collected[:want]

    def read_transcript(
        self, session_id: SessionId, request: TranscriptRead = TranscriptRead()
    ) -> tuple[TranscriptRow, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            return TranscriptCut(self._ctx, session_id).transcript(session_id, request)
        ancestors = "true" if request.include_lineage else "false"
        want, skip = request.limit, request.offset
        if want == 0:
            return ()

        if request.view is TranscriptView.DISPLAY:
            return self._read_display_transcript(session_id, ancestors, request.latest, want, skip)

        extra = (
            {"include_compacted": "true", "include_inactive": "true"}
            if request.view is TranscriptView.ALL
            else None
        )
        keep = (lambda raw: True) if request.view is TranscriptView.ALL else is_active
        collected = (
            self._collect_latest_rows(session_id, ancestors, keep, want, skip, extra)
            if request.latest
            else self._collect_forward_rows(session_id, ancestors, keep, int(request.after_id or 0), want, skip, extra)
        )
        return tuple(transcript_row(raw, str(session_id)) for raw in collected)

    def read_conversation(
        self, session_id: SessionId, request: ConversationRequest = ConversationRequest()
    ) -> tuple[ConversationMessage, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            return TranscriptCut(self._ctx, session_id).conversation(session_id, request)
        rows = self.read_transcript(
            session_id,
            TranscriptRead(view=request.view, include_lineage=request.include_lineage),
        )
        return tuple(
            conversation_message(
                row,
                include_row_ids=request.include_row_ids,
                keep_summary=request.repair_alternation,
            )
            for row in rows
        )

    def read_resume_conversations(self, session_id: SessionId) -> ResumeConversations:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            return TranscriptCut(self._ctx, session_id).resume(session_id)
        model = self.read_conversation(
            session_id,
            ConversationRequest(
                view=TranscriptView.ACTIVE,
                include_lineage=False,
                repair_alternation=True,
                include_row_ids=True,
            ),
        )
        display = self.read_conversation(
            session_id,
            ConversationRequest(
                view=TranscriptView.DISPLAY,
                include_lineage=True,
                repair_alternation=False,
                include_row_ids=True,
            ),
        )
        return ResumeConversations(model=model, display=display)

    def active_watermark(self, session_id: SessionId) -> Watermark:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'active_watermark')
        tail = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=1))
        return Watermark(last_active=tail[-1].id if tail else None)

    def active_message_ids(self, session_id: SessionId) -> tuple[MessageId, ...]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'active_message_ids')
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE))
        return tuple(r.id for r in rows)

    def transcript_cursor_state(
        self, session_id: SessionId, through_id: MessageId, lineage_ids: Sequence[SessionId]
    ) -> tuple[int, int, int]:
        sessions = AuroraSessions(self._ctx)
        live = 0
        inactive = 0
        rev = 0
        for sid in lineage_ids:
            rec = sessions.get(sid)
            if rec is not None:
                rev += rec.transcript_revision
            rows = self.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL))
            for r in rows:
                if r.visibility is RowVisibility.ACTIVE:
                    if sid != session_id or int(r.id) <= int(through_id):
                        live += 1
                else:
                    inactive += 1
        return live, inactive, rev

    def conversation_revision(self, session_id: SessionId, *, include_lineage: bool = False) -> ConversationRevision:
        from ._lineage import AuroraLineage

        ids = AuroraLineage(self._ctx).resume_lineage_ids(session_id) if include_lineage else (session_id,)
        sessions = AuroraSessions(self._ctx)
        active_count = 0
        max_id = 0
        rev = 0
        for sid in ids:
            rec = sessions.get(sid)
            if rec is not None:
                rev += rec.transcript_revision
            for r in self.read_transcript(sid, TranscriptRead(view=TranscriptView.ACTIVE)):
                active_count += 1
                max_id = max(max_id, int(r.id))
        return ConversationRevision(
            lineage_ids=ids,
            active_count=active_count,
            max_active_id=max_id,
            transcript_revision=rev,
        )

    def latest_conversation_role(self, session_id: SessionId) -> Optional[str]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'latest_conversation_role')
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=50))
        for r in reversed(rows):
            if r.role not in ("session_meta", "system"):
                return r.role
        return None

    def latest_dialogue_message(self, session_id: SessionId) -> Optional[str]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'latest_dialogue_message')
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=50))
        for r in reversed(rows):
            if r.role in ("user", "assistant") and isinstance(r.content, str) and r.content.strip():
                return r.content
        return None

    def latest_row_id(
        self, session_id: SessionId, *, role: str = "user", offset: int = 0, require_text: bool = True
    ) -> Optional[MessageId]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'latest_row_id', role=role, offset=offset, require_text=require_text)
        if role not in ("user", "assistant") or offset < 0:
            return None
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE))
        matched: list[MessageId] = []
        for r in reversed(rows):
            if r.role != role:
                continue
            if require_text and (not isinstance(r.content, str) or not r.content.strip()):
                continue
            matched.append(r.id)
            if len(matched) > offset:
                return matched[offset]
        return None

    def message_role(self, session_id: SessionId, message_id: MessageId) -> Optional[str]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_tail import select
            return select(self._ctx, session_id, 'message_role', message_id=message_id)
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ACTIVE))
        for r in rows:
            if r.id == message_id:
                return r.role
        return None

    def display_count(self, session_id: SessionId) -> int:
        return len(self.read_transcript(session_id, TranscriptRead(view=TranscriptView.DISPLAY)))

    def count_all(self) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.catalog_metrics import CatalogMetrics
            return CatalogMetrics(self._ctx).message_count()
        out = self._ctx.transport.request(
            "GET",
            "/v1/sessions/stats",
            query={"profile_name": self._ctx.profile},
        )
        return int((out or {}).get("messages") or 0)

    def has_any_message(self) -> bool:
        return self.count_all() > 0

    def read_prompt_page(
        self, session_id: SessionId, row_id: MessageId, *, limit: int = 120
    ) -> Optional[PromptPage]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            from .coordination_cp.transcript_pages import prompt_page
            return prompt_page(TranscriptCut(self._ctx, session_id), session_id, row_id, limit)
        out = self._ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/messages/around",
            query={
                "row_id": int(row_id),
                "limit": limit,
                "profile_name": self._ctx.profile,
            },
            entity_id=str(session_id),
        )
        if not out:
            return None
        messages = tuple(
            transcript_row(m, str(session_id))
            for m in (out.get("messages") or ())
            if isinstance(m, dict)
        )
        pag = out.get("pagination") if isinstance(out.get("pagination"), dict) else {}
        return PromptPage(
            messages=messages,
            row_id=MessageId(int(pag.get("row_id", row_id))),
            limit=int(pag.get("limit", limit)),
            returned=int(pag.get("returned", len(messages))),
            offset=int(pag.get("offset", 0)),
            total=int(pag.get("total", len(messages))),
            has_older=bool(pag.get("has_older", False)),
            has_newer=bool(pag.get("has_newer", False)),
        )

    def read_session_timeline(
        self, session_id: SessionId, *, limit: int = 500, after_row_id: int = 0
    ) -> SessionTimeline:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            from .coordination_cp.transcript_pages import timeline
            return timeline(TranscriptCut(self._ctx, session_id), session_id, limit, after_row_id)
        out = self._ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/timeline",
            query={
                "limit": limit,
                "after_row_id": after_row_id,
                "profile_name": self._ctx.profile,
            },
            entity_id=str(session_id),
        )
        if not out:
            return SessionTimeline(
                entries=(),
                limit=limit,
                after_row_id=after_row_id,
                returned=0,
                total=0,
                has_more=False,
                next_cursor=None,
            )
        entries = tuple(timeline_entry(e) for e in (out.get("entries") or ()) if isinstance(e, dict))
        pag = out.get("pagination") if isinstance(out.get("pagination"), dict) else {}
        next_cur = pag.get("next_cursor")
        return SessionTimeline(
            entries=entries,
            limit=int(pag.get("limit", limit)),
            after_row_id=int(pag.get("after_row_id", after_row_id)),
            returned=int(pag.get("returned", len(entries))),
            total=int(pag.get("total", len(entries))),
            has_more=bool(pag.get("has_more", False)),
            next_cursor=int(next_cur) if next_cur is not None else None,
        )

    def session_events(
        self,
        session_id: SessionId,
        *,
        event_kind: Optional[str] = None,
        after_id: int = 0,
        limit: int = 200,
        include_lineage: bool = True,
        unacknowledged_only: bool = False,
    ) -> tuple[SessionEvent, ...]:
        params: dict[str, Any] = {
            "profile_name": self._ctx.profile,
            "after_id": after_id,
            "limit": min(1000, max(1, int(limit))),
            "include_ancestors": "true" if include_lineage else "false",
        }
        if event_kind:
            params["event_kind"] = event_kind
        out = self._ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/events",
            query=params,
            entity_id=str(session_id),
        )
        if event_kind == "prompt.submission":
            self._validate_submission_page(session_id, out, after_id, params["limit"])
        if not out:
            return ()
        events = [
            session_event(e, str(session_id))
            for e in (out.get("events") or ())
            if isinstance(e, dict)
        ]
        if unacknowledged_only:
            events = [e for e in events if not e.acknowledged]
        return tuple(events)

    def find_pr_url_hits(self, session_ids: Sequence[SessionId]) -> tuple[PrUrlHit, ...]:
        hits: list[PrUrlHit] = []
        for sid in session_ids:
            if not sid:
                continue
            for row in self.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL)):
                if row.role == "tool" and isinstance(row.content, str) and "/pull/" in row.content:
                    hits.append(PrUrlHit(session_id=sid, content=row.content))
        return tuple(hits)

    def read_around(self, session_id: SessionId, anchor: MessageId, *, window: int = 5) -> AnchoredWindow:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            return TranscriptCut(self._ctx, session_id).around(session_id, anchor, window)
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL))
        idx = next((i for i, r in enumerate(rows) if r.id == anchor), None)
        if idx is None:
            return AnchoredWindow(window=(), before=0, after=0)
        lo = max(0, idx - max(0, window))
        hi = min(len(rows), idx + max(0, window) + 1)
        return AnchoredWindow(
            window=tuple(_to_message_record(r) for r in rows[lo:hi]),
            before=lo,
            after=len(rows) - hi,
        )

    def read_anchored_view(
        self,
        session_id: SessionId,
        anchor: MessageId,
        *,
        window: int = 5,
        bookend: int = 3,
        keep_roles: Optional[tuple[str, ...]] = ("user", "assistant"),
    ) -> AnchoredView:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.transcript_reads import TranscriptCut
            return TranscriptCut(self._ctx, session_id).around(session_id, anchor, window, bookend=bookend, keep_roles=keep_roles)
        rows = self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL))
        idx = next((i for i, r in enumerate(rows) if r.id == anchor), None)
        if idx is None:
            return AnchoredView(window=(), before=0, after=0, bookend_start=(), bookend_end=())
        lo = max(0, idx - max(0, window))
        hi = min(len(rows), idx + max(0, window) + 1)
        kept_set = set(keep_roles) if keep_roles is not None else None

        def keep(r: TranscriptRow) -> bool:
            return kept_set is None or r.role in kept_set

        win = tuple(_to_message_record(r) for r in rows[lo:hi] if r.id == anchor or keep(r))
        start_bk = tuple(
            _to_message_record(r) for r in rows[:lo] if keep(r) and r.content not in (None, "")
        )[: max(0, bookend)]
        end_bk = tuple(
            _to_message_record(r) for r in rows[hi:] if keep(r) and r.content not in (None, "")
        )[-max(0, bookend) :] if bookend > 0 else ()
        return AnchoredView(window=win, before=lo, after=len(rows) - hi, bookend_start=start_bk, bookend_end=end_bk)

    def read_compression_cooldown(self, session_id: SessionId, at: float) -> Optional[CompressionCooldown]:
        if self._ctx.coordination_owner is not None:
            saved = self.read_compression_cooldown_snapshot(session_id)
            if saved.until is None or float(saved.until) <= at:
                return None
            return CompressionCooldown(until=float(saved.until), error=saved.error)
        rec = AuroraSessions(self._ctx).get(session_id)
        if rec is None or rec.compression_failure_cooldown_until is None:
            return None
        if rec.compression_failure_cooldown_until <= at:
            return None
        return CompressionCooldown(until=rec.compression_failure_cooldown_until, error=rec.compression_failure_error)

    def read_compression_cooldown_snapshot(self, session_id: SessionId) -> CooldownSnapshot:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_cooldown import snapshot
            return snapshot(self._ctx, session_id)
        rec = AuroraSessions(self._ctx).get(session_id)
        if rec is None:
            return CooldownSnapshot(present=False)
        return CooldownSnapshot(
            present=True,
            until=rec.compression_failure_cooldown_until,
            error=rec.compression_failure_error,
        )

    def assert_resume_safe(self, session_id: SessionId, *, max_messages: int, tip_only: bool = False) -> int:
        if max_messages < 0:
            raise ValueError("max_messages must be >= 0")
        if max_messages == 0:
            return 0
        rows = self.read_transcript(
            session_id,
            TranscriptRead(
                view=TranscriptView.ACTIVE if tip_only else TranscriptView.DISPLAY,
                limit=max_messages + 1,
                include_lineage=not tip_only,
            ),
        )
        if len(rows) > max_messages:
            raise ResumeTooLarge(
                len(rows),
                max_messages,
                scope="in this session" if tip_only else "across its lineage",
            )
        return len(rows)

    def has_platform_message_id(self, session_id: SessionId, platform_message_id: str) -> bool:
        if not platform_message_id:
            return False
        for row in self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL)):
            if row.platform_message_id == platform_message_id:
                return True
        return False

    def has_gateway_input_owner(self, session_id: SessionId, owner: str) -> bool:
        if not owner:
            return False
        for row in self.read_transcript(session_id, TranscriptRead(view=TranscriptView.ALL)):
            if (
                row.role == "user"
                and not row.observed
                and row.visibility is not RowVisibility.REWOUND
                and isinstance(row.display_metadata, Mapping)
                and row.display_metadata.get("gateway_input_owner") == owner
            ):
                return True
        return False

    def read_snapshot(self) -> ContextManager[ReadCheck]:
        @contextmanager
        def _ctx_mgr() -> Iterator[ReadCheck]:
            yield ReadCheck(lambda: True, pinned=False)

        return _ctx_mgr()

    def latest_conversation_boundary(self, peer: ConversationPeer) -> int | None:
        from .coordination_cp.conversation_generations import latest

        return latest(self._ctx, peer)
