"""Session lineage, compression chains and compressor counters over the control plane."""

from __future__ import annotations

import math
import time
import uuid
from typing import Any, Mapping, Optional, Sequence

from ..conversation.lineage import CompressionChild, LineageRepository
from ..conversation.messages import (
    ConversationMessage,
    ConversationRequest,
    NewMessage,
    RowStamp,
    TranscriptRead,
    TranscriptView,
)
from ..conversation.sessions import (
    END_REASON_COMPRESSION,
    SessionLineageKind,
    SessionRecord,
    is_automatic_end_reason,
)
from ..core.errors import CompressionPublishRefused, Conflict, PersistenceError
from ..core.identity import MessageId, SessionId
from ._base import Context, UnsupportedRepository
from ._codec import row_snapshot, session_record
from ._transport import quote
from .coordination_cp.session_identity import SessionIdentity
from .coordination_cp.session_records import SessionRecords

__all__ = ["AuroraLineage"]

_MAX_HOPS = 100
_FORK_KEYS = ("_branched_from", "_delegate_from", "_reset_from")
_NON_CONTINUATION_SOURCES = frozenset({"subagent", "tool", "oneshot", "cron"})


def _is_card_working_session_id(sid: SessionId | str) -> bool:
    return str(sid or "").startswith("card_sess_")


def _is_card_working_record(rec: SessionRecord) -> bool:
    return (
        _is_card_working_session_id(rec.session_id)
        or rec.model_config.get("session_role") == "card_working_session"
        or rec.model_config.get("parent_edge_kind") == "card_working_session"
    )


def _has_non_continuation_edge_kind(rec: SessionRecord) -> bool:
    edge = str(rec.model_config.get("parent_edge_kind") or "").strip()
    return bool(edge and edge != "compression")


def _is_kanban_rec(rec: SessionRecord) -> bool:
    return rec.source == "kanban" or rec.created_source == "kanban"


def _truncate_non_card_path(session_id: SessionId, path: Sequence[Any]) -> tuple[SessionId, ...]:
    if _is_card_working_session_id(session_id):
        return tuple(SessionId(str(sid)) for sid in path)
    kept: list[SessionId] = []
    for sid in path:
        if _is_card_working_session_id(str(sid)):
            break
        kept.append(SessionId(str(sid)))
    return tuple(kept) if kept else (session_id,)


def _sanitize_descendant_payload(session_id: SessionId, out: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not out or _is_card_working_session_id(session_id):
        return out
    sanitized = dict(out)
    raw_path = sanitized.get("path")
    if isinstance(raw_path, list) and raw_path:
        truncated = [str(sid) for sid in _truncate_non_card_path(session_id, raw_path)]
        sanitized["path"] = truncated
        sanitized["session_id"] = truncated[-1]
        sanitized["changed"] = truncated[-1] != str(session_id)
        return sanitized
    resolved = sanitized.get("session_id")
    if resolved and _is_card_working_session_id(str(resolved)):
        sanitized["session_id"] = str(session_id)
        sanitized["changed"] = False
    return sanitized


def _clean_deadline(value: Optional[float]) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0.0:
        return None
    return parsed


class AuroraLineage(UnsupportedRepository):
    """``LineageRepository`` backed by ``/v1/sessions/{id}``, ``/latest-descendant`` and ``/compression-state``."""

    _name = "lineage"
    _protocol = LineageRepository

    def _sessions(self):
        from ._sessions import AuroraSessions

        return AuroraSessions(self._ctx)

    def _patch_compression_state(self, session_id: SessionId, values: dict[str, Any]) -> bool:
        self._ctx.require_writable()
        out = self._ctx.transport.request(
            "PATCH",
            f"/v1/sessions/{quote(session_id)}/compression-state",
            body={"values": values, "merge_max": []},
            entity="session",
            entity_id=str(session_id),
        )
        return bool((out or {}).get("updated"))

    # ── writes ──

    def publish_compression_child(
        self,
        parent_session_id: SessionId,
        child: CompressionChild,
        handoff: Sequence[NewMessage],
        *,
        compression_lock_holder: Optional[str] = None,
        require_compression_lease: bool = True,
        require_lease_refresh: bool = False,
        lease_ttl_seconds: float = 300.0,
        watermark: Optional[MessageId] = None,
        watermark_ceiling: Optional[MessageId] = None,
    ) -> tuple[RowStamp, ...]:
        from ._messages import AuroraMessages

        ctx: Context = self._ctx
        ctx.require_writable()
        if not handoff:
            raise CompressionPublishRefused(parent_session_id, "handoff messages must be non-empty")

        sessions = self._sessions()
        parent_found = sessions._fetch(parent_session_id)
        if parent_found is None:
            raise CompressionPublishRefused(parent_session_id, f"parent session {parent_session_id!r} not found")
        parent_raw = parent_found[0]
        parent = session_record(parent_raw)
        if parent.ended_at is not None and not is_automatic_end_reason(parent.end_reason):
            raise CompressionPublishRefused(
                parent_session_id,
                f"parent session {parent_session_id!r} is already ended ({parent.end_reason})",
            )
        if sessions._fetch(child.session_id) is not None:
            raise Conflict("session", str(child.session_id))

        # End the parent with end_reason="compression".
        if parent.ended_at is not None:
            # Automatic end already present: overwrite end_reason to compression.
            ctx.transport.request(
                "PUT",
                f"/v1/sessions/{quote(parent_session_id)}",
                body={"ended_at": time.time(), "metadata": {"end_reason": END_REASON_COMPRESSION}, **ctx.rollback_owner_fields()},
                entity="session",
                entity_id=str(parent_session_id),
            )
        else:
            ctx.transport.request(
                "PATCH",
                f"/v1/sessions/{quote(parent_session_id)}/lifecycle-state",
                body={"operation": "end", "end_reason": END_REASON_COMPRESSION, **ctx.rollback_owner_fields()},
                entity="session",
                entity_id=str(parent_session_id),
            )

        # Create the continuation child copying routing/peer/git metadata from parent.
        lineage_id = str(parent_raw.get("lineage_id") or parent_session_id)
        child_config = dict(child.model_config) if child.model_config is not None else dict(parent.model_config)
        child_meta: dict[str, Any] = {
            "created_source": parent.created_source or parent.source,
            "user_id": parent.user_id,
            "session_key": parent.session_key,
            "chat_id": parent.chat_id,
            "chat_type": parent.chat_type,
            "thread_id": parent.thread_id,
            "display_name": parent.display_name,
            "origin": dict(parent.origin) if parent.origin is not None else None,
            "git_repo_root": parent.git_repo_root,
            "transport_profile": parent.transport_profile,
            "system_prompt": child.system_prompt if child.system_prompt is not None else parent.system_prompt,
            "model_config": child_config or None,
        }
        child_body: dict[str, Any] = {
            "lineage_id": lineage_id,
            "parent_session_id": str(parent_session_id),
            "source": child.source,
            "profile_name": child.profile_name or parent.profile_name or ctx.profile,
            "model": child.model if child.model is not None else parent.model,
            "cwd": child.cwd or parent.cwd,
            "git_branch": parent.git_branch,
            "title": parent.title,
            "archived": parent.archived,
            "pinned": parent.pinned,
            "hidden": parent.hidden,
            "metadata": {k: v for k, v in child_meta.items() if v is not None},
        }
        ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(child.session_id)}",
            body={**{k: v for k, v in child_body.items() if v is not None}, **ctx.rollback_owner_fields()},
            entity="session",
            entity_id=str(child.session_id),
        )

        msgs = AuroraMessages(ctx)
        stamps: list[RowStamp] = []
        now = time.time()
        for msg in handoff:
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
            mid = msgs.append(child.session_id, to_write)
            stamps.append(
                RowStamp(
                    id=mid,
                    timestamp=float(ts),
                    db_row_snapshot=row_snapshot(to_write.role, to_write.content, uid),
                    message_uid=uid,
                    tool_call_uids=to_write.tool_call_uids,
                    tool_call_uid=to_write.tool_call_uid,
                )
            )

        # Clone active parent rows in (watermark, watermark_ceiling] after the handoff.
        if watermark is not None:
            tail = msgs.read_transcript(
                parent_session_id,
                TranscriptRead(view=TranscriptView.ACTIVE, after_id=watermark),
            )
            for row in tail:
                if watermark_ceiling is not None and int(row.id) > int(watermark_ceiling):
                    break
                clone_msg = NewMessage(
                    role=row.role,
                    content=row.content,
                    timestamp=row.timestamp,
                    tool_calls=tuple(row.tool_calls) if isinstance(row.tool_calls, list) else (),
                    tool_name=row.tool_name,
                    tool_call_id=row.tool_call_id,
                    display_kind=row.display_kind,
                    compressed_summary=row.compressed_summary,
                    api_content=row.api_content,
                    display_metadata=row.display_metadata,
                    platform_message_id=row.platform_message_id,
                    observed=row.observed,
                    effect_disposition=row.effect_disposition,
                    finish_reason=row.finish_reason,
                    reasoning=row.reasoning,
                    reasoning_content=row.reasoning_content,
                    message_uid=f"cmp_{uuid.uuid4().hex}",
                    token_count=row.token_count,
                )
                msgs.append(child.session_id, clone_msg)

        return tuple(stamps)

    def reopen_orphaned_compression(self, session_id: SessionId) -> bool:
        ctx: Context = self._ctx
        ctx.require_writable()
        rec = self._sessions().get(session_id)
        if rec is None or rec.end_reason != END_REASON_COMPRESSION:
            return False
        if self.tip(session_id) != session_id:
            return False
        ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={"clear_ended_at": True, "metadata": {"end_reason": None}, **ctx.rollback_owner_fields()},
            entity="session",
            entity_id=str(session_id),
        )
        return True

    def finalize_orphaned_compression_children(self) -> int:
        self._ctx.require_writable()
        return 0

    def stamp_legacy_compression_chains(self) -> int:
        self._ctx.require_writable()
        return 0

    def set_compression_fallback_streak(self, session_id: SessionId, value: int) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import change
            change(self._ctx, session_id, 'compression_fallback_streak', value)
            return
        self._patch_compression_state(session_id, {"compression_fallback_streak": max(0, int(value))})

    def set_compression_ineffective_count(self, session_id: SessionId, value: int) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import change
            change(self._ctx, session_id, 'compression_ineffective_count', value)
            return
        self._patch_compression_state(session_id, {"compression_ineffective_count": max(0, int(value))})

    def set_compression_overload_streak(self, session_id: SessionId, value: int) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import change
            change(self._ctx, session_id, 'compression_overload_streak', value)
            return
        self._patch_compression_state(session_id, {"compression_overload_streak": max(0, int(value))})

    def increment_compression_overload_streak(self, session_id: SessionId) -> Optional[int]:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import change
            return change(self._ctx, session_id, 'compression_overload_streak', bump=True)
        self._ctx.require_writable()
        rec = self._sessions().get(session_id)
        if rec is None:
            return None
        new_value = max(0, rec.compression_overload_streak) + 1
        self._patch_compression_state(session_id, {"compression_overload_streak": new_value})
        return new_value

    def set_compression_recovery_deadline(self, session_id: SessionId, deadline: Optional[float]) -> None:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import change
            change(self._ctx, session_id, 'compression_recovery_deadline', deadline)
            return
        self._patch_compression_state(session_id, {"compression_recovery_deadline": _clean_deadline(deadline)})

    # ── reads ──

    def _latest_descendant(self, session_id: SessionId) -> Optional[dict[str, Any]]:
        out = self._ctx.transport.request(
            "GET",
            f"/v1/sessions/{quote(session_id)}/latest-descendant",
            query={"profile_name": self._ctx.profile},
            entity="session",
            entity_id=str(session_id),
        )
        return _sanitize_descendant_payload(session_id, out)

    def tip(self, session_id: SessionId) -> SessionId:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).tip(session_id)
        out = self._latest_descendant(session_id)
        if not out:
            return session_id
        path = out.get("path")
        if isinstance(path, list) and path:
            return _truncate_non_card_path(session_id, path)[-1]
        resolved = out.get("session_id")
        if resolved and (
            _is_card_working_session_id(session_id) or not _is_card_working_session_id(str(resolved))
        ):
            return SessionId(str(resolved))
        return session_id

    def chain(self, session_id: SessionId) -> tuple[SessionId, ...]:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).chain(session_id)
        out = self._latest_descendant(session_id)
        if not out:
            return (session_id,)
        path = out.get("path")
        if isinstance(path, list) and path:
            return _truncate_non_card_path(session_id, path)
        resolved = out.get("session_id")
        if resolved and str(resolved) != str(session_id):
            if _is_card_working_session_id(session_id) or not _is_card_working_session_id(str(resolved)):
                return (session_id, SessionId(str(resolved)))
        return (session_id,)

    def lineage(self, session_id: SessionId) -> tuple[SessionId, ...]:
        if self._ctx.coordination_owner is not None:
            return SessionRecords(self._ctx, session_id).lineage(session_id)
        sessions = self._sessions()
        found = sessions._fetch(session_id)
        if found is None:
            return ()
        rec = session_record(found[0])
        if (
            rec.source in _NON_CONTINUATION_SOURCES
            or _is_card_working_record(rec)
            or _has_non_continuation_edge_kind(rec)
            or (
                rec.parent_session_id is not None
                and rec.lineage_kind is not SessionLineageKind.NONE
                and rec.lineage_origin_id == rec.parent_session_id
            )
        ):
            return (session_id,)
        lineage_ids = found[1]
        if not _is_card_working_session_id(session_id):
            lineage_ids = tuple(lid for lid in lineage_ids if not _is_card_working_session_id(lid))
        if session_id in lineage_ids:
            return lineage_ids
        return (session_id,)

    def tips(self, session_ids):
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return {}
        if self._ctx.coordination_owner is not None:
            identity = SessionIdentity(self._ctx, ids[0])
            return {sid: identity.tip(sid) for sid in ids}
        return {sid: self.tip(sid) for sid in ids}

    def owned_lineages(self, session_ids):
        ids = tuple(dict.fromkeys(session_ids))
        if not ids:
            return {}
        if self._ctx.coordination_owner is not None:
            # Both observations are owner/readiness fenced. Share their detached values
            # only for this call; never turn a startup read cut into a durable cache.
            membership = SessionIdentity(self._ctx, ids[0])
            owned = [sid for sid in ids if membership.owns(sid)]
            if not owned:
                return {}
            records = SessionRecords(self._ctx, owned[0])
            return {sid: records.lineage(sid) for sid in owned}
        sessions = self._sessions()
        return {sid: self.lineage(sid) for sid in ids if sessions.owns_session(sid)}

    def conversation_root(self, session_id: SessionId) -> SessionId:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).conversation_root(session_id)
        sessions = self._sessions()
        cur = session_id
        seen: set[SessionId] = set()
        for _ in range(_MAX_HOPS):
            if cur in seen:
                break
            seen.add(cur)
            rec = sessions.get(cur)
            if rec is None or not rec.parent_session_id:
                return cur
            parent = sessions.get(rec.parent_session_id)
            if parent is None:
                return cur
            cur = parent.session_id
        return cur

    def tool_rotation_root(self, session_id: SessionId) -> SessionId:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).tool_root(session_id)
        sessions = self._sessions()
        cur = sessions.get(session_id)
        if cur is None or cur.source != "tool":
            return session_id
        seen: set[SessionId] = {cur.session_id}
        for _ in range(_MAX_HOPS):
            parent_id = cur.parent_session_id
            if not parent_id or parent_id in seen:
                break
            if any(str(cur.model_config.get(k) or "") == str(parent_id) for k in _FORK_KEYS):
                break
            parent = sessions.get(parent_id)
            if parent is None or parent.source != "tool" or parent.end_reason != END_REASON_COMPRESSION:
                break
            seen.add(parent.session_id)
            cur = parent
        return cur.session_id

    def is_fork_child(self, session_id: SessionId) -> bool:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).fork(session_id)
        rec = self._sessions().get(session_id)
        if rec is None:
            return False
        if rec.source == "tool":
            return True
        if rec.parent_session_id is None:
            return False
        return any(
            str(rec.model_config.get(k) or "") == str(rec.parent_session_id)
            for k in ("_branched_from", "_delegate_from")
        )

    def is_compression_child(self, child: SessionRecord) -> bool:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, child.session_id).compression_child(dict(
                source=child.source, parent_session_id=child.parent_session_id, model_config=child.model_config))
        if (
            not child.parent_session_id
            or child.source in _NON_CONTINUATION_SOURCES
            or _is_card_working_record(child)
            or _has_non_continuation_edge_kind(child)
        ):
            return False
        if any(str(child.model_config.get(k) or "") == str(child.parent_session_id) for k in _FORK_KEYS):
            return False
        parent = self._sessions().get(child.parent_session_id)
        if parent is None or parent.end_reason != END_REASON_COMPRESSION:
            return False
        if _is_card_working_record(parent):
            return False
        if _is_kanban_rec(child) and not _is_kanban_rec(parent):
            return False
        return True

    def resolve_resume_target(self, session_id: SessionId) -> SessionId:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).resume_target(session_id)
        resolved = session_id
        try:
            out = self._latest_descendant(session_id)
            if not out:
                return session_id
            path_raw = out.get("path")
            if isinstance(path_raw, list) and path_raw:
                return _truncate_non_card_path(session_id, path_raw)[-1]
            tip_val = out.get("session_id")
            if tip_val and (
                _is_card_working_session_id(session_id) or not _is_card_working_session_id(str(tip_val))
            ):
                resolved = SessionId(str(tip_val))
        except (PersistenceError, ValueError, TypeError):  # contract: resolve_resume_target never raises
            return resolved
        return resolved

    def resume_lineage_ids(self, session_id: SessionId) -> tuple[SessionId, ...]:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).resume(session_id)
        sessions = self._sessions()
        cur = sessions.get(session_id)
        if cur is None:
            return (session_id,)
        chain_rev: list[SessionId] = [cur.session_id]
        seen: set[SessionId] = {cur.session_id}
        for _ in range(_MAX_HOPS):
            if not cur.parent_session_id or cur.parent_session_id in seen:
                break
            if (
                cur.source in _NON_CONTINUATION_SOURCES
                or _is_card_working_record(cur)
                or _has_non_continuation_edge_kind(cur)
            ):
                break
            if any(str(cur.model_config.get(k) or "") == str(cur.parent_session_id) for k in _FORK_KEYS):
                break
            parent = sessions.get(cur.parent_session_id)
            if (
                parent is None
                or parent.end_reason != END_REASON_COMPRESSION
                or _is_card_working_record(parent)
                or (_is_kanban_rec(cur) and not _is_kanban_rec(parent))
            ):
                break
            seen.add(parent.session_id)
            chain_rev.append(parent.session_id)
            cur = parent
        chain_rev.reverse()
        return tuple(chain_rev)

    def delegated_child_lineage_ids(self, session_id: SessionId) -> tuple[SessionId, ...]:
        if self._ctx.coordination_owner is not None:
            return SessionIdentity(self._ctx, session_id).delegated(session_id)
        rec = self._sessions().get(session_id)
        if rec is None or not rec.model_config.get("_delegate_from"):
            return (session_id,)
        return self.resume_lineage_ids(session_id)

    def delegate_descendant_ids(self, session_id: SessionId) -> tuple[SessionId, ...]:
        sessions = self._sessions()
        start = sessions.get(session_id)
        if start is None or start.model_config.get("_delegate_from"):
            return ()

        # Walk up to collect ancestors (stopping before a delegate and after a branch).
        ancestors: list[SessionId] = []
        seen_up: set[SessionId] = set()
        cur: Optional[SessionRecord] = start
        for _ in range(_MAX_HOPS):
            if cur is None or cur.session_id in seen_up:
                break
            if cur.model_config.get("_delegate_from"):
                break
            seen_up.add(cur.session_id)
            ancestors.append(cur.session_id)
            if cur.model_config.get("_branched_from") or not cur.parent_session_id:
                break
            cur = sessions.get(cur.parent_session_id)

        delegates: list[SessionId] = []
        seen_del: set[SessionId] = set()
        frontier = list(ancestors)
        visited_parents: set[SessionId] = set()
        while frontier:
            pid = frontier.pop()
            if pid in visited_parents:
                continue
            visited_parents.add(pid)
            page = self._ctx.transport.request(
                "GET", "/v1/sessions",
                query={
                    "profile_name": self._ctx.profile, "parent_session_id": str(pid),
                    "archived": "include", "include_hidden": "true",
                    "include_children": "true", "include_subagents": "true", "limit": 500,
                },
            )
            for raw in (page or {}).get("sessions") or ():
                if not isinstance(raw, dict) or "id" not in raw:
                    continue
                child_rec = session_record(raw)
                if child_rec.model_config.get("_delegate_from") or child_rec.source == "subagent":
                    for seg in self.chain(child_rec.session_id):
                        if seg not in seen_del:
                            seen_del.add(seg)
                            delegates.append(seg)
                            frontier.append(seg)
        return tuple(delegates)

    def current_segments(self, session_ids: Sequence[SessionId]) -> Mapping[SessionId, SessionId]:
        unique = list(dict.fromkeys(SessionId(str(s)) for s in session_ids if s))
        if not unique:
            return {}
        out: dict[SessionId, SessionId] = {}
        try:
            resp = self._ctx.transport.request(
                "POST",
                "/v1/sessions/batch",
                body={
                    "session_ids": [str(s) for s in unique],
                    "profile_name": self._ctx.profile,
                    "include_lineage": True,
                },
            )
        except PersistenceError:
            resp = None

        if isinstance(resp, dict) and isinstance(resp.get("sessions"), dict):
            sessions_map = resp["sessions"]
            lineage_map = resp.get("lineage_ids") if isinstance(resp.get("lineage_ids"), dict) else {}
            for sid in unique:
                raw = sessions_map.get(str(sid))
                if not isinstance(raw, dict):
                    continue
                rec = session_record(raw)
                if rec.end_reason == END_REASON_COMPRESSION:
                    lin = lineage_map.get(str(sid))
                    if isinstance(lin, list) and lin:
                        out[sid] = _truncate_non_card_path(sid, lin)[-1]
                    else:
                        out[sid] = self.tip(sid)
                else:
                    out[sid] = sid
            return out

        sessions = self._sessions()
        for sid in unique:
            rec = sessions.get(sid)
            if rec is None:
                continue
            out[sid] = self.tip(sid) if rec.end_reason == END_REASON_COMPRESSION else sid
        return out

    def ancestor_display_prefix(self, session_id: SessionId) -> tuple[ConversationMessage, ...]:
        from ._messages import AuroraMessages

        ids = self.resume_lineage_ids(session_id)
        if len(ids) <= 1:
            return ()
        msgs = AuroraMessages(self._ctx)
        collected: list[ConversationMessage] = []
        for ancestor_id in ids[:-1]:
            collected.extend(
                msgs.read_conversation(
                    ancestor_id,
                    ConversationRequest(view=TranscriptView.DISPLAY, include_lineage=False, include_row_ids=False),
                )
            )
        return tuple(collected)

    def compression_fallback_streak(self, session_id: SessionId) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import read
            return read(self._ctx, session_id, 'compression_fallback_streak', int, 0)
        rec = self._sessions().get(session_id)
        return max(0, rec.compression_fallback_streak) if rec else 0

    def compression_ineffective_count(self, session_id: SessionId) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import read
            return read(self._ctx, session_id, 'compression_ineffective_count', int, 0)
        rec = self._sessions().get(session_id)
        return max(0, rec.compression_ineffective_count) if rec else 0

    def compression_overload_streak(self, session_id: SessionId) -> int:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import read
            return read(self._ctx, session_id, 'compression_overload_streak', int, 0)
        rec = self._sessions().get(session_id)
        return max(0, rec.compression_overload_streak) if rec else 0

    def compression_recovery_deadline(self, session_id: SessionId) -> float:
        if self._ctx.coordination_owner is not None:
            from .coordination_cp.compression_counters import read
            return read(self._ctx, session_id, 'compression_recovery_deadline', float, 0.0)
        rec = self._sessions().get(session_id)
        if rec is None or rec.compression_recovery_deadline is None:
            return 0.0
        val = _clean_deadline(rec.compression_recovery_deadline)
        return val if val is not None else 0.0
