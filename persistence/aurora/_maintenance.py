"""Session maintenance (prune, sweeps, idle archive, export/import, worktree probes) over the control plane."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Mapping, Optional, Sequence

from ..conversation.messages import NewMessage, TranscriptRead, TranscriptRow, TranscriptView
from ..conversation.sessions import (
    CANONICAL_BOT_CHAT_TITLE,
    END_REASON_COMPRESSION,
    SessionRecord,
)
from ..core.errors import ExportTooLarge
from ..core.identity import JsonValue, SessionId
from ..housekeeping.maintenance import (
    GHOST_SESSION_MIN_AGE,
    GHOST_SESSION_SOURCE,
    IMPORT_MAX_MESSAGES_PER_SESSION,
    IMPORT_MAX_SESSIONS,
    IMPORT_MAX_TOTAL_MESSAGES,
    ORPHAN_REAP_END_REASON,
    SESSION_PROJECTION_FIELDS,
    STALE_OPEN_EMPTY_MIN_AGE,
    STALE_OPEN_EMPTY_SOURCES,
    ForeignImportResult,
    ForeignOrigin,
    ForeignTurn,
    ImportResult,
    PruneCandidate,
    PruneCriteria,
    PruneReclaimEstimate,
    PruneResult,
    SessionExport,
    SessionExportRow,
    SessionLineageExport,
    SessionMaintenance,
    TreeServeFacts,
)
from ._base import Context, UnsupportedRepository
from ._runtime_physical import lifecycle
from ._codec import session_record
from ._transport import quote

__all__ = ["AuroraMaintenance"]

_PAGE = 500


def _recency(rec: SessionRecord) -> Optional[float]:
    return rec.last_activity_at if rec.last_activity_at is not None else rec.started_at


def _cwd_matches(cwd: Optional[str], prefix: str) -> bool:
    if not cwd:
        return False
    clean_prefix = prefix.rstrip("/")
    clean_cwd = cwd.rstrip("/")
    return clean_cwd == clean_prefix or clean_cwd.startswith(clean_prefix + "/")


def _in_bounds(value: float, lo: Optional[float], hi: Optional[float]) -> bool:
    if lo is not None and value < lo:
        return False
    if hi is not None and value > hi:
        return False
    return True


def _is_pinned_lineage(rec: SessionRecord, by_id: Mapping[SessionId, SessionRecord]) -> bool:
    cur: Optional[SessionRecord] = rec
    seen: set[SessionId] = set()
    while cur is not None and cur.session_id not in seen:
        if cur.pinned:
            return True
        seen.add(cur.session_id)
        if not cur.parent_session_id:
            break
        parent = by_id.get(cur.parent_session_id)
        if parent is None or parent.end_reason != END_REASON_COMPRESSION:
            break
        cur = parent
    return False


def _matches_prune_flags(
    rec: SessionRecord,
    by_id: Mapping[SessionId, SessionRecord],
    criteria: PruneCriteria,
    *,
    open_only: bool,
    pinned_only: bool,
) -> bool:
    if open_only:
        if rec.ended_at is not None:
            return False
    elif not criteria.include_open and rec.ended_at is None:
        return False

    if pinned_only:
        if not rec.pinned:
            return False
    elif not criteria.include_pinned and _is_pinned_lineage(rec, by_id):
        return False

    if criteria.lineage_tips_only and (
        rec.end_reason == END_REASON_COMPRESSION or rec.title == CANONICAL_BOT_CHAT_TITLE
    ):
        return False
    return True


def _matches_prune_identity(rec: SessionRecord, source: Optional[str], criteria: PruneCriteria) -> bool:
    if criteria.archived is not None and rec.archived != criteria.archived:
        return False
    exact_pairs = (
        (source, rec.source),
        (criteria.end_reason, rec.end_reason),
        (criteria.user_id, rec.user_id),
        (criteria.chat_id, rec.chat_id),
        (criteria.chat_type, rec.chat_type),
    )
    if any(wanted and actual != wanted for wanted, actual in exact_pairs):
        return False
    if criteria.cwd_prefix and not _cwd_matches(rec.cwd, criteria.cwd_prefix):
        return False
    like_pairs = (
        (criteria.title_like, rec.title),
        (criteria.model_like, rec.model),
        (criteria.branch_like, rec.git_branch),
    )
    if any(needle and needle.lower() not in (value or "").lower() for needle, value in like_pairs):
        return False
    if criteria.provider and (rec.billing_provider or "").lower() != criteria.provider.lower():
        return False
    return True


def _matches_prune_window(
    rec: SessionRecord,
    last_active_before: Optional[float],
    criteria: PruneCriteria,
) -> bool:
    recency = _recency(rec)
    if last_active_before is not None:
        if recency is None or recency >= last_active_before:
            return False
        if rec.end_reason == ORPHAN_REAP_END_REASON and (
            rec.ended_at is None or rec.ended_at >= last_active_before
        ):
            return False
    if criteria.last_active_after is not None and (recency is None or recency <= criteria.last_active_after):
        return False
    if criteria.started_before is not None and rec.started_at >= criteria.started_before:
        return False
    if criteria.started_after is not None and rec.started_at <= criteria.started_after:
        return False
    return True


def _matches_prune_metrics(rec: SessionRecord, criteria: PruneCriteria) -> bool:
    tokens = rec.input_tokens + rec.output_tokens
    cost = float(
        rec.actual_cost_usd
        if rec.actual_cost_usd is not None
        else (rec.estimated_cost_usd if rec.estimated_cost_usd is not None else 0.0)
    )
    return (
        _in_bounds(rec.message_count, criteria.min_messages, criteria.max_messages)
        and _in_bounds(tokens, criteria.min_tokens, criteria.max_tokens)
        and _in_bounds(cost, criteria.min_cost, criteria.max_cost)
        and _in_bounds(rec.tool_call_count, criteria.min_tool_calls, criteria.max_tool_calls)
    )


def _filter_whole_lineages(
    matched: list[SessionRecord],
    by_id: Mapping[SessionId, SessionRecord],
    children_by_parent: Mapping[SessionId, list[SessionRecord]],
) -> list[SessionRecord]:
    selected_ids = {r.session_id for r in matched}
    changed = True
    while changed:
        changed = False
        for sid in list(selected_ids):
            rec = by_id[sid]
            if rec.end_reason != END_REASON_COMPRESSION:
                continue
            # Keep compression ancestor if any continuation child is not selected.
            conts = [
                c
                for c in children_by_parent.get(sid, ())
                if c.source != "tool" and c.lineage_origin_id != sid
            ]
            if any(c.session_id not in selected_ids for c in conts):
                selected_ids.discard(sid)
                changed = True
    return [r for r in matched if r.session_id in selected_ids]


def _export_row(rec: SessionRecord, *, include_last_active: bool = False) -> SessionExportRow:
    return SessionExportRow(
        id=rec.session_id,
        runtime_revision=rec.runtime_revision,
        runtime_generation=rec.runtime_generation,
        source=rec.source,
        created_source=rec.created_source,
        user_id=rec.user_id,
        session_key=rec.session_key,
        chat_id=rec.chat_id,
        chat_type=rec.chat_type,
        thread_id=rec.thread_id,
        display_name=rec.display_name,
        origin_json=rec.origin_json,
        expiry_finalized=int(rec.expiry_finalized),
        model=rec.model,
        model_config=rec.model_config_json,
        system_prompt=rec.system_prompt,
        system_prompt_hash=rec.system_prompt_hash,
        parent_session_id=rec.parent_session_id,
        started_at=rec.started_at,
        ended_at=rec.ended_at,
        end_reason=rec.end_reason,
        message_count=rec.message_count,
        tool_call_count=rec.tool_call_count,
        input_tokens=rec.input_tokens,
        output_tokens=rec.output_tokens,
        cache_read_tokens=rec.cache_read_tokens,
        cache_write_tokens=rec.cache_write_tokens,
        reasoning_tokens=rec.reasoning_tokens,
        cwd=rec.cwd,
        git_branch=rec.git_branch,
        git_repo_root=rec.git_repo_root,
        git_metadata_generation=rec.git_metadata_generation,
        billing_provider=rec.billing_provider,
        billing_base_url=rec.billing_base_url,
        billing_mode=rec.billing_mode,
        estimated_cost_usd=rec.estimated_cost_usd,
        actual_cost_usd=rec.actual_cost_usd,
        cost_status=rec.cost_status,
        cost_source=rec.cost_source,
        pricing_version=rec.pricing_version,
        title=rec.title,
        title_source=rec.title_source.value if rec.title_source is not None else None,
        last_activity_at=rec.last_activity_at,
        last_activity_description=rec.last_activity_description,
        last_activity_provenance=rec.last_activity_provenance,
        api_call_count=rec.api_call_count,
        handoff_state=rec.handoff_state,
        handoff_platform=rec.handoff_platform,
        handoff_error=rec.handoff_error,
        compression_failure_cooldown_until=rec.compression_failure_cooldown_until,
        compression_failure_error=rec.compression_failure_error,
        compression_fallback_streak=rec.compression_fallback_streak,
        compression_ineffective_count=rec.compression_ineffective_count,
        compression_recovery_deadline=rec.compression_recovery_deadline,
        compression_overload_streak=rec.compression_overload_streak,
        profile_name=rec.profile_name,
        transport_profile=rec.transport_profile,
        rewind_count=rec.rewind_count,
        archived=int(rec.archived),
        auto_archived=int(rec.auto_archived),
        pinned=int(rec.pinned),
        hidden=int(rec.hidden),
        last_read_at=rec.last_read_at,
        tool_names=rec.tool_names,
        transcript_revision=rec.transcript_revision,
        prompt_cache_clock=rec.prompt_cache_clock,
        last_active=_recency(rec) if include_last_active else None,
        reset_from=rec.reset_from,
        branched_from=rec.branched_from,
    )


class AuroraMaintenance(UnsupportedRepository):
    """``SessionMaintenance`` backed by ``/v1/sessions`` and ``/v1/sessions/{id}`` DELETE/PATCH."""

    _name = "maintenance"
    _protocol = SessionMaintenance

    def _all_records(self, *, source: Optional[str] = None, cwd_prefix: Optional[str] = None) -> list[SessionRecord]:
        ctx: Context = self._ctx
        if ctx.coordination_owner is not None:
            from .coordination_cp.catalog_listing import CatalogListing

            catalog = CatalogListing(ctx)
            records = [session_record(raw) for sid in catalog.rows
                       if (raw := catalog.rich(sid, False)) is not None]
            return [rec for rec in records if (not source or rec.source == source)
                    and (not cwd_prefix or _cwd_matches(rec.cwd, cwd_prefix))]
        records: list[SessionRecord] = []
        seen: set[str] = set()
        offset = 0
        while True:
            query: dict[str, Any] = {
                "profile_name": ctx.profile,
                "order": "created",
                "archived": "include",
                "include_hidden": "true",
                "include_children": "true",
                "include_subagents": "true",
                "limit": _PAGE,
                "offset": offset,
            }
            if source:
                query["source"] = source
            if cwd_prefix:
                query["cwd_prefix"] = cwd_prefix
            page = ctx.transport.request("GET", "/v1/sessions", query=query)
            batch = [r for r in ((page or {}).get("sessions") or ()) if isinstance(r, dict) and "id" in r]
            for raw in batch:
                sid = str(raw["id"])
                if sid in seen:
                    continue
                seen.add(sid)
                records.append(session_record(raw))
            if len(batch) < _PAGE:
                break
            offset += _PAGE
        return records

    def _select_prune(
        self,
        older_than_days: Optional[float],
        source: Optional[str],
        criteria: PruneCriteria,
        *,
        open_only: bool = False,
        pinned_only: bool = False,
        whole_lineages: bool = False,
    ) -> tuple[list[SessionRecord], int]:
        if older_than_days is not None and older_than_days < 0:
            raise ValueError("older_than_days must be >= 0")
        last_active_before = criteria.last_active_before
        if (
            older_than_days is not None
            and last_active_before is None
            and criteria.started_before is None
        ):
            last_active_before = time.time() - older_than_days * 86400.0

        all_rows = self._all_records()
        by_id = {r.session_id: r for r in all_rows}
        children_by_parent: dict[SessionId, list[SessionRecord]] = {}
        for r in all_rows:
            if r.parent_session_id is not None:
                children_by_parent.setdefault(r.parent_session_id, []).append(r)

        matched = [
            rec
            for rec in all_rows
            if _matches_prune_flags(rec, by_id, criteria, open_only=open_only, pinned_only=pinned_only)
            and _matches_prune_identity(rec, source, criteria)
            and _matches_prune_window(rec, last_active_before, criteria)
            and _matches_prune_metrics(rec, criteria)
        ]

        if whole_lineages and matched:
            matched = _filter_whole_lineages(matched, by_id, children_by_parent)

        matched.sort(key=lambda r: (_recency(r) or 0.0, r.started_at))
        return matched, len(all_rows)

    # ── writes ──

    def prune_sessions(
        self,
        older_than_days: Optional[float] = 90,
        source: Optional[str] = None,
        *,
        criteria: PruneCriteria = PruneCriteria(),
        exclude_active_write_guards: bool = False,
        media_root: str,
    ) -> PruneResult:
        from ._admissions import AuroraAdmissions

        ctx: Context = self._ctx
        ctx.require_writable()
        if criteria.include_open:
            raise ValueError("prune_sessions refuses criteria.include_open")
        selected, _ = self._select_prune(older_than_days, source, criteria, whole_lineages=True)
        admissions = AuroraAdmissions(ctx)
        deleted: list[SessionId] = []
        for rec in selected:
            if admissions.ledger_busy(str(rec.session_id), str(rec.session_id)):
                continue
            out = ctx.transport.request(
                "DELETE",
                f"/v1/sessions/{quote(rec.session_id)}",
                entity="session",
                entity_id=str(rec.session_id),
            )
            if out and out.get("deleted", True):
                deleted.append(rec.session_id)
        return PruneResult(count=len(deleted), deleted_ids=tuple(deleted))

    def prune_empty_ghost_sessions(self, *, media_root: str) -> tuple[SessionId, ...]:
        from ._admissions import AuroraAdmissions

        ctx: Context = self._ctx
        ctx.require_writable()
        cutoff = time.time() - GHOST_SESSION_MIN_AGE.total_seconds()
        admissions = AuroraAdmissions(ctx)
        deleted: list[SessionId] = []
        for rec in self._all_records(source=GHOST_SESSION_SOURCE):
            if (
                rec.ended_at is None
                or rec.title
                or rec.message_count > 0
                or rec.started_at >= cutoff
                or admissions.ledger_busy(str(rec.session_id), str(rec.session_id))
            ):
                continue
            out = ctx.transport.request(
                "DELETE",
                f"/v1/sessions/{quote(rec.session_id)}",
                entity="session",
                entity_id=str(rec.session_id),
            )
            if out and out.get("deleted", True):
                deleted.append(rec.session_id)
        return tuple(deleted)

    def prune_stale_open_empty_sessions(self, *, media_root: str) -> tuple[SessionId, ...]:
        from ._admissions import AuroraAdmissions

        ctx: Context = self._ctx
        ctx.require_writable()
        cutoff = time.time() - STALE_OPEN_EMPTY_MIN_AGE.total_seconds()
        reap_sources = set(STALE_OPEN_EMPTY_SOURCES)
        admissions = AuroraAdmissions(ctx)
        deleted: list[SessionId] = []
        for rec in self._all_records():
            recency = _recency(rec) or rec.started_at
            if (
                rec.ended_at is not None
                or rec.source not in reap_sources
                or rec.title
                or rec.pinned
                or rec.message_count > 0
                or rec.started_at >= cutoff
                or recency >= cutoff
                or admissions.ledger_busy(str(rec.session_id), str(rec.session_id))
            ):
                continue
            out = ctx.transport.request(
                "DELETE",
                f"/v1/sessions/{quote(rec.session_id)}",
                entity="session",
                entity_id=str(rec.session_id),
            )
            if out and out.get("deleted", True):
                deleted.append(rec.session_id)
        return tuple(deleted)

    def sweep_orphaned_sessions(
        self,
        *,
        max_idle_seconds: float,
        sources: tuple[str, ...] = ("tui", "desktop", "subagent"),
        exclude_ids: tuple[str, ...] = (),
        exclude_pinned: bool = False,
        heartbeat_staleness_seconds: Optional[float] = None,
        heartbeat_ownership_grace_seconds: Optional[float] = None,
        respect_gateway_heartbeats: bool = True,
    ) -> tuple[SessionId, ...]:
        ctx: Context = self._ctx
        ctx.require_writable()
        clean_sources = {s for s in sources if s}
        if max_idle_seconds <= 0 or not clean_sources:
            return ()
        cutoff = time.time() - max_idle_seconds
        excluded = set(exclude_ids)
        ended: list[SessionId] = []
        for rec in self._all_records():
            if rec.ended_at is not None or rec.source not in clean_sources or str(rec.session_id) in excluded:
                continue
            if exclude_pinned and rec.pinned:
                continue
            recency = _recency(rec) or rec.started_at
            if rec.started_at >= cutoff or recency >= cutoff:
                continue
            out = lifecycle(ctx, rec.session_id, {"operation": "end", "end_reason": ORPHAN_REAP_END_REASON})
            if out and out.get("updated"):
                ended.append(rec.session_id)
        return tuple(ended)

    def auto_archive_lineage(self, session_id: SessionId) -> bool:
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        ctx.require_writable()
        sessions = AuroraSessions(ctx)
        found = sessions._fetch(session_id)
        if found is None:
            return False
        for member in found[1]:
            m_rec = sessions.get(member)
            if m_rec is not None and not m_rec.archived:
                sessions._patch(member, {"archived": True, "metadata": {"auto_archived": True}})
        return True

    def import_foreign_history(
        self, origin: ForeignOrigin, messages: Sequence[ForeignTurn], *, title: str, cwd: Optional[str], profile: str
    ) -> ForeignImportResult:
        from ._messages import AuroraMessages

        ctx: Context = self._ctx
        ctx.require_writable()
        existing = self.find_foreign_import(origin)
        if existing is not None:
            return ForeignImportResult(session_id=existing, already_imported=True)
        sid = SessionId(f"{origin.tool}_{uuid.uuid4().hex[:16]}")
        ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(sid)}",
            body={
                "source": origin.tool,
                "profile_name": profile or ctx.profile,
                "title": title,
                "cwd": cwd,
                "metadata": {"origin": {"imported_from": origin.as_dict()}},
            },
            entity="session",
            entity_id=str(sid),
        )
        msgs = AuroraMessages(ctx)
        for turn in messages:
            msgs.append(sid, NewMessage(role=turn.role, content=turn.content))
        return ForeignImportResult(session_id=sid, already_imported=False)

    def register_backend_heartbeat(
        self,
        *,
        backend_id: str,
        pid: int,
        started_at: float,
        last_heartbeat: Optional[float] = None,
        profile: str = "",
        host: str = "",
    ) -> None:
        self._ctx.require_writable()

    def clear_backend_heartbeat(self, backend_id: str) -> bool:
        self._ctx.require_writable()
        return False

    def import_sessions(self, sessions: Sequence[Mapping[str, JsonValue]]) -> ImportResult:
        from ._messages import AuroraMessages
        from ._sessions import AuroraSessions

        ctx: Context = self._ctx
        ctx.require_writable()
        if len(sessions) > IMPORT_MAX_SESSIONS:
            raise ValueError(f"cannot import more than {IMPORT_MAX_SESSIONS} sessions at once")
        errors: list[JsonValue] = []
        seen_ids: set[str] = set()
        total_msgs = 0
        for idx, entry in enumerate(sessions):
            if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
                errors.append({"index": idx, "error": "session entry must be an object with non-empty string id"})
                continue
            sid = entry["id"].strip()
            if sid in seen_ids:
                errors.append({"index": idx, "session_id": sid, "error": "duplicate session id"})
                continue
            seen_ids.add(sid)
            raw_msgs = entry.get("messages") or []
            if not isinstance(raw_msgs, list):
                errors.append({"index": idx, "session_id": sid, "error": "messages must be a list"})
                continue
            if len(raw_msgs) > IMPORT_MAX_MESSAGES_PER_SESSION:
                errors.append({"index": idx, "session_id": sid, "error": "too many messages in session"})
                continue
            total_msgs += len(raw_msgs)
            if total_msgs > IMPORT_MAX_TOTAL_MESSAGES:
                errors.append({"index": idx, "session_id": sid, "error": "too many total messages"})
                continue
        if errors:
            return ImportResult(ok=False, imported=0, skipped=0, detached=0, errors=tuple(errors))

        sess_repo = AuroraSessions(ctx)
        msg_repo = AuroraMessages(ctx)
        imported_ids: list[SessionId] = []
        skipped_ids: list[SessionId] = []
        detached = 0
        for entry in sessions:
            sid = SessionId(str(entry["id"]).strip())
            if sess_repo._fetch(sid) is not None:
                skipped_ids.append(sid)
                continue
            parent_id = entry.get("parent_session_id")
            if isinstance(parent_id, str) and parent_id and parent_id not in seen_ids and sess_repo._fetch(SessionId(parent_id)) is None:
                parent_id = None
                detached += 1
            body: dict[str, Any] = {
                "source": str(entry.get("source") or "import"),
                "profile_name": ctx.profile,
                "title": entry.get("title"),
                "model": entry.get("model"),
                "cwd": entry.get("cwd"),
                "git_branch": entry.get("git_branch"),
                "parent_session_id": parent_id,
                "archived": bool(entry.get("archived")),
                "pinned": bool(entry.get("pinned")),
                "hidden": bool(entry.get("hidden")),
                "started_at": entry.get("started_at"),
                "ended_at": entry.get("ended_at"),
                "metadata": {
                    k: v
                    for k, v in {
                        "end_reason": entry.get("end_reason"),
                        "title_source": entry.get("title_source"),
                        "system_prompt": entry.get("system_prompt"),
                        "auto_archived": bool(entry.get("auto_archived")) if entry.get("archived") else False,
                    }.items()
                    if v is not None
                },
            }
            ctx.transport.request(
                "PUT",
                f"/v1/sessions/{quote(sid)}",
                body={k: v for k, v in body.items() if v is not None},
                entity="session",
                entity_id=str(sid),
            )
            for raw_msg in entry.get("messages") or ():
                if isinstance(raw_msg, Mapping) and raw_msg.get("role"):
                    msg_repo.append(sid, NewMessage.from_live(raw_msg))
            imported_ids.append(sid)
        return ImportResult(
            ok=True,
            imported=len(imported_ids),
            skipped=len(skipped_ids),
            detached=detached,
            imported_ids=tuple(imported_ids),
            skipped_ids=tuple(skipped_ids),
        )

    # ── reads ──

    def list_prune_candidates(
        self,
        older_than_days: Optional[float] = None,
        source: Optional[str] = None,
        *,
        criteria: PruneCriteria = PruneCriteria(),
        whole_lineages: bool = False,
    ) -> tuple[PruneCandidate, ...]:
        selected, _ = self._select_prune(older_than_days, source, criteria, whole_lineages=whole_lineages)
        return tuple(
            PruneCandidate(
                session_id=r.session_id,
                source=r.source,
                title=r.title,
                model=r.model,
                started_at=r.started_at,
                last_active=_recency(r),
                ended_at=r.ended_at,
                message_count=r.message_count,
                archived=int(r.archived),
            )
            for r in selected
        )

    def count_prune_matches(
        self,
        older_than_days: Optional[float] = None,
        source: Optional[str] = None,
        *,
        criteria: PruneCriteria = PruneCriteria(),
        pinned_only: bool = False,
    ) -> int:
        selected, _ = self._select_prune(older_than_days, source, criteria, pinned_only=pinned_only)
        return len(selected)

    def count_open_prune_matches(
        self,
        older_than_days: Optional[float] = None,
        source: Optional[str] = None,
        *,
        criteria: PruneCriteria = PruneCriteria(),
    ) -> int:
        if criteria.include_open:
            return 0
        selected, _ = self._select_prune(older_than_days, source, criteria, open_only=True)
        return len(selected)

    def prune_reclaim_estimate(
        self,
        older_than_days: Optional[float],
        source: Optional[str] = None,
        *,
        criteria: PruneCriteria = PruneCriteria(),
        whole_lineages: bool = True,
        measure_total_bytes: bool = True,
    ) -> PruneReclaimEstimate:
        selected, total = self._select_prune(older_than_days, source, criteria, whole_lineages=whole_lineages)
        if not selected:
            return PruneReclaimEstimate(prunable=0, total=total, prunable_bytes=0, total_bytes=None)
        from ._messages import AuroraMessages

        msgs = AuroraMessages(self._ctx)
        prunable_bytes = 0
        for rec in selected:
            if rec.message_count == 0:
                continue
            for row in msgs.read_transcript(rec.session_id, TranscriptRead(view=TranscriptView.ALL)):
                prunable_bytes += len(json.dumps(row.content, ensure_ascii=False).encode("utf-8")) if row.content is not None else 0
        return PruneReclaimEstimate(
            prunable=len(selected),
            total=total,
            prunable_bytes=prunable_bytes,
            total_bytes=None,
        )

    def list_idle_archive_candidates(self, idle_days: float, *, exclude_pinned: bool = True) -> tuple[SessionId, ...]:
        if idle_days < 0:
            return ()
        cutoff = time.time() - idle_days * 86400.0
        candidates: list[SessionRecord] = []
        for rec in self._all_records():
            if rec.archived or rec.end_reason == END_REASON_COMPRESSION:
                continue
            if rec.hidden and rec.title == CANONICAL_BOT_CHAT_TITLE:
                continue
            if exclude_pinned and rec.pinned:
                continue
            recency = _recency(rec)
            if recency is not None and recency < cutoff:
                candidates.append(rec)
        candidates.sort(key=lambda r: r.started_at)
        return tuple(r.session_id for r in candidates)

    def export_session(
        self, session_id: SessionId, include_compacted: bool = False, include_inactive: bool = False
    ) -> Optional[SessionExport]:
        from ._messages import AuroraMessages
        from ._sessions import AuroraSessions

        rec = AuroraSessions(self._ctx).get(session_id)
        if rec is None:
            return None
        view = (
            TranscriptView.ALL
            if include_inactive
            else (TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE)
        )
        rows = AuroraMessages(self._ctx).read_transcript(session_id, TranscriptRead(view=view))
        return SessionExport(session=_export_row(rec), messages=rows)

    def export_session_lineage(
        self, session_id: SessionId, include_compacted: bool = False, include_inactive: bool = False
    ) -> Optional[SessionLineageExport]:
        from ._lineage import AuroraLineage

        ids = AuroraLineage(self._ctx).resume_lineage_ids(session_id)
        segments: list[SessionExport] = []
        merged: list[TranscriptRow] = []
        for sid in ids:
            exp = self.export_session(sid, include_compacted=include_compacted, include_inactive=include_inactive)
            if exp is not None:
                segments.append(exp)
                merged.extend(exp.messages)
        if not segments:
            return None
        return SessionLineageExport(
            segments=tuple(segments),
            lineage_session_ids=tuple(s.session.id for s in segments),
            message_count=len(merged),
            messages=tuple(merged),
        )

    def export_all(
        self, source: Optional[str] = None, include_compacted: bool = False, include_inactive: bool = False
    ) -> tuple[SessionExport, ...]:
        from ._messages import AuroraMessages

        records = self._all_records(source=source)
        records.sort(key=lambda r: (_recency(r) or 0.0, r.started_at, str(r.session_id)), reverse=True)
        view = (
            TranscriptView.ALL
            if include_inactive
            else (TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE)
        )
        msgs = AuroraMessages(self._ctx)
        return tuple(
            SessionExport(
                session=_export_row(rec, include_last_active=True),
                messages=msgs.read_transcript(rec.session_id, TranscriptRead(view=view)),
            )
            for rec in records[:100_000]
        )

    def assert_export_safe(self, session_id: SessionId, max_messages: int) -> int:
        if max_messages < 0:
            raise ValueError("max_messages must be >= 0")
        if max_messages == 0:
            return 0
        from ._messages import AuroraMessages

        rows = AuroraMessages(self._ctx).read_transcript(
            session_id, TranscriptRead(view=TranscriptView.ALL, limit=max_messages + 1)
        )
        if len(rows) > max_messages:
            raise ExportTooLarge(session_id, len(rows), max_messages)
        return len(rows)

    def find_foreign_import(self, origin: ForeignOrigin) -> Optional[SessionId]:
        for rec in self._all_records(source=origin.tool):
            if not isinstance(rec.origin, Mapping):
                continue
            imp = rec.origin.get("imported_from")
            if not isinstance(imp, Mapping) or imp.get("tool") != origin.tool:
                continue
            if origin.foreign_session_id:
                if imp.get("foreign_session_id") == origin.foreign_session_id:
                    return rec.session_id
            elif imp.get("path") == origin.path:
                return rec.session_id
        return None

    def session_projection_revision(self, *, busy_timeout_s: float = 0.05) -> Optional[tuple[int, int]]:
        del busy_timeout_s
        return None

    def session_projection_digest(self, *, busy_timeout_s: float = 0.05) -> Optional[tuple[tuple[str, ...], bytes]]:
        records = self._all_records()
        records.sort(key=lambda r: str(r.session_id))
        digest = hashlib.blake2b(digest_size=16)
        for rec in records:
            row = rec.as_session_row()
            values = [row.get(col) for col in SESSION_PROJECTION_FIELDS]
            digest.update(json.dumps(values, ensure_ascii=False, default=str).encode("utf-8"))
        return SESSION_PROJECTION_FIELDS, digest.digest()

    def retained_tree_is_live(self, worktree_path: str, *, pending_only: bool = False) -> bool:
        from ._admissions import AuroraAdmissions

        records = [r for r in self._all_records(cwd_prefix=worktree_path) if _cwd_matches(r.cwd, worktree_path)]
        if not records:
            return False
        ids = [str(r.session_id) for r in records]
        if AuroraAdmissions(self._ctx).has_pending(session_ids=ids):
            return True
        if pending_only:
            return False
        return any(r.message_count > 0 for r in records)

    def tree_served_sessions(self, worktree_path: str) -> TreeServeFacts:
        records = [r for r in self._all_records(cwd_prefix=worktree_path) if _cwd_matches(r.cwd, worktree_path)]
        if any(r.ended_at is None for r in records):
            return TreeServeFacts(served=True, chat_ids=frozenset())
        chats = frozenset(r.chat_id for r in records if r.chat_id)
        return TreeServeFacts(served=False, chat_ids=chats)
