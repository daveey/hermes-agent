"""Aurora primary & write-through overrides for ``SessionMessagesMixin``."""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from agent.message_metadata import stamp_message_uid
from hermes_state_messages import _coerce_timestamp, _parse_tool_calls
from hermes_state_identity import _tool_call_uid_map, _tool_call_uid_or_none, _uid_list

logger = logging.getLogger(__name__)


def _aurora_message_kwargs(
    m: dict[str, Any],
    *,
    profile_name: str,
) -> dict[str, Any]:
    return {
        "role": str(m.get("role") or "user"),
        "content": m.get("content"),
        "message_uid": m.get("message_uid"),
        "tool_name": m.get("tool_name"),
        "tool_call_id": m.get("tool_call_id"),
        "tool_calls": _parse_tool_calls(m.get("tool_calls")),
        "token_count": m.get("token_count"),
        "finish_reason": m.get("finish_reason"),
        "timestamp": m.get("timestamp"),
        "display_kind": m.get("display_kind"),
        "display_metadata": m.get("display_metadata") if isinstance(m.get("display_metadata"), dict) else None,
        "reasoning": m.get("reasoning"),
        "reasoning_content": m.get("reasoning_content"),
        **{key: m.get(key) for key in (
            "reasoning_details", "codex_reasoning_items", "codex_message_items",
            "api_content", "effect_disposition",
        )},
        "tool_call_uids": _tool_call_uid_map(m) or None,
        "absorbed_message_uids": _uid_list(m.get("_absorbed_message_uids", m.get("absorbed_message_uids"))) or None,
        "tool_call_uid": _tool_call_uid_or_none(m),
        "platform_message_id": m.get("platform_message_id") or m.get("message_id"),
        "observed": bool(m.get("observed")),
        "compressed_summary": bool(m.get("_compressed_summary")),
        "profile_name": profile_name,
    }


def _sync_append_batch(db: Any, session_id: str, messages: list[dict[str, Any]]) -> None:
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_append_message

    if not is_aurora_sessions_enabled():
        return
    prof = db._aurora_profile_name()
    for m in messages:
        if isinstance(m, dict):
            sync_append_message(session_id, **_aurora_message_kwargs(m, profile_name=prof))


class SessionMessagesAuroraMixin:
    """Aurora primary & write-through mixin placed ahead of ``SessionMessagesMixin`` in MRO."""

    def append_message(
        self, session_id: str, role: str, content: str | None = None, tool_name: str | None = None,
        tool_calls: Any = None, tool_call_id: str | None = None, token_count: int | None = None,
        finish_reason: str | None = None, reasoning: str | None = None,
        reasoning_content: str | None = None, reasoning_details: Any = None,
        codex_reasoning_items: Any = None, codex_message_items: Any = None,
        platform_message_id: str | None = None, observed: bool = False,
        effect_disposition: Optional[str] = None, _compressed_summary: bool = False,
        timestamp: Any = None, api_content: Optional[str] = None,
        display_kind: Optional[str] = None, display_metadata: Optional[dict[str, Any]] = None,
        compression_lock_holder: Optional[str] = None, turn_lease_holder: Optional[str] = None,
        turn_lease_ttl_seconds: float = 300.0, message_uid: Optional[str] = None,
    ) -> int:
        parsed_tc = _parse_tool_calls(tool_calls)
        message_timestamp = _coerce_timestamp(timestamp, time.time())
        if not message_uid:
            holder: dict[str, Any] = {}
            stamp_message_uid(holder)
            message_uid = holder.get("message_uid")
        aurora_kwargs = {
            "role": role,
            "content": content,
            "message_uid": message_uid,
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "tool_calls": parsed_tc,
            "token_count": token_count,
            "finish_reason": finish_reason,
            "timestamp": message_timestamp,
            "display_kind": display_kind,
            "display_metadata": display_metadata if isinstance(display_metadata, dict) else None,
            "reasoning": reasoning,
            "reasoning_content": reasoning_content,
            "reasoning_details": reasoning_details,
            "codex_reasoning_items": codex_reasoning_items,
            "codex_message_items": codex_message_items,
            "api_content": api_content,
            "effect_disposition": effect_disposition,
            "platform_message_id": platform_message_id,
            "observed": bool(observed),
            "compressed_summary": bool(_compressed_summary),
            "profile_name": self._aurora_profile_name(),
        }
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_append_message

            identity = {"role": role, "tool_call_id": tool_call_id}
            self._stamp_tool_call_uids(identity, parsed_tc, {})
            aurora_kwargs["tool_call_uids"] = _tool_call_uid_map(identity) or None
            aurora_kwargs["tool_call_uid"] = _tool_call_uid_or_none(identity)
            return primary_append_message(session_id, **aurora_kwargs)
        msg_id = super().append_message(
            session_id, role, content=content, tool_name=tool_name, tool_calls=tool_calls,
            tool_call_id=tool_call_id, token_count=token_count, finish_reason=finish_reason,
            reasoning=reasoning, reasoning_content=reasoning_content,
            reasoning_details=reasoning_details, codex_reasoning_items=codex_reasoning_items,
            codex_message_items=codex_message_items, platform_message_id=platform_message_id,
            observed=observed, effect_disposition=effect_disposition,
            _compressed_summary=_compressed_summary, timestamp=message_timestamp,
            api_content=api_content, display_kind=display_kind,
            display_metadata=display_metadata, compression_lock_holder=compression_lock_holder,
            turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds,
            message_uid=message_uid,
        )
        from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_append_message

        if is_aurora_sessions_enabled():
            sync_append_message(session_id, **aurora_kwargs)
        return msg_id

    def record_kanban_notice(
        self, session_id: str, content: str, metadata: dict[str, Any], *,
        message: Optional[dict[str, Any]] = None, reject_active_turn: bool = True,
    ) -> tuple[int, bool]:
        notice_id = metadata.get("notice_id")
        if not notice_id:
            raise ValueError("Kanban notice requires a stable notice_id")
        msg_copy: dict[str, Any] = dict(message) if message else {"content": content}
        if not msg_copy.get("message_uid"):
            stamp_message_uid(msg_copy)
        ts = float(msg_copy.get("timestamp") or time.time())
        msg_copy["timestamp"] = ts
        if getattr(self, "_aurora_primary", False):
            for existing in self.get_messages(session_id, limit=50, latest=True):
                meta = existing.get("display_metadata")
                if isinstance(meta, dict) and meta.get("notice_id") == notice_id:
                    return int(existing.get("id") or 0), False
            from hermes_cli.aurora_sessions import primary_append_message

            msg_id = primary_append_message(
                session_id,
                role="user",
                content=content,
                message_uid=msg_copy.get("message_uid"),
                timestamp=ts,
                display_kind="kanban_notice",
                display_metadata=metadata if isinstance(metadata, dict) else None,
                profile_name=self._aurora_profile_name(),
            )
            return int(msg_id or 0), True
        msg_id, inserted = super().record_kanban_notice(
            session_id, content, metadata, message=msg_copy, reject_active_turn=reject_active_turn,
        )
        if inserted:
            from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_append_message

            if is_aurora_sessions_enabled():
                sync_append_message(
                    session_id,
                    role="user",
                    content=content,
                    message_uid=msg_copy.get("message_uid"),
                    timestamp=ts,
                    display_kind="kanban_notice",
                    display_metadata=metadata if isinstance(metadata, dict) else None,
                    profile_name=self._aurora_profile_name(),
                )
        return msg_id, inserted

    def append_messages_batch(
        self, session_id: str, messages: list[dict[str, Any]],
        compression_lock_holder: Optional[str] = None,
        turn_lease_holder: Optional[str] = None,
        chunk_rows: Optional[int] = None,
        turn_lease_ttl_seconds: float = 300.0,
    ) -> int:
        if not messages:
            return 0
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_append_message

            prof = self._aurora_profile_name()
            count = 0
            tool_index: dict[str, str] = {}
            for m in messages:
                if not isinstance(m, dict):
                    continue
                if not m.get("message_uid"):
                    stamp_message_uid(m)
                self._stamp_tool_call_uids(m, _parse_tool_calls(m.get("tool_calls")), tool_index)
                new_id = primary_append_message(session_id, **_aurora_message_kwargs(m, profile_name=prof))
                if type(new_id) is int and new_id > 0:
                    m["_row_id"] = new_id
                count += 1
            return count
        if chunk_rows is not None and len(messages) > chunk_rows:
            return super().append_messages_batch(
                session_id, messages, compression_lock_holder=compression_lock_holder,
                turn_lease_holder=turn_lease_holder, chunk_rows=chunk_rows,
                turn_lease_ttl_seconds=turn_lease_ttl_seconds,
            )
        inserted = super().append_messages_batch(
            session_id, messages, compression_lock_holder=compression_lock_holder,
            turn_lease_holder=turn_lease_holder, chunk_rows=chunk_rows,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds,
        )
        if inserted > 0:
            _sync_append_batch(self, session_id, messages)
        return inserted

    def set_latest_matching_message_display_kind(
        self, session_id: str, *, role: str, content: str, display_kind: str,
        display_metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support set_latest_matching_message_display_kind")
        return super().set_latest_matching_message_display_kind(
            session_id, role=role, content=content, display_kind=display_kind,
            display_metadata=display_metadata,
        )

    def set_message_reaction(
        self, session_id: str, message_row_id: int, emoji: Optional[str], *, author: str = "user",
    ) -> Optional[list[dict[str, Any]]]:
        if not session_id or message_row_id is None:
            return None
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support set_message_reaction")
        return super().set_message_reaction(session_id, message_row_id, emoji, author=author)

    def get_message_reactions(self, session_id: str, message_row_id: int) -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            return []
        return super().get_message_reactions(session_id, message_row_id)

    def take_unseen_reactions(self, session_id: str, *, author: str = "user") -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            return []
        return super().take_unseen_reactions(session_id, author=author)

    def latest_message_row_id(
        self, session_id: str, *, role: str = "user", offset: int = 0, require_text: bool = True,
    ) -> Optional[int]:
        if not session_id or role not in {"user", "assistant"} or offset < 0:
            return None
        if getattr(self, "_aurora_primary", False):
            msgs = self.get_messages(session_id, limit=max(50, int(offset) + 20), latest=True)
            matched = [
                m.get("id") for m in reversed(msgs)
                if m.get("role") == role and m.get("active", 1)
                and (not require_text or str(m.get("content") or "").strip())
            ]
            return int(matched[offset]) if offset < len(matched) and matched[offset] is not None else None
        return super().latest_message_row_id(session_id, role=role, offset=offset, require_text=require_text)

    def latest_conversation_role(self, session_id: str) -> Optional[str]:
        if getattr(self, "_aurora_primary", False):
            tail = self.latest_conversation_tail(session_id)
            return tail["role"] if tail else None
        return super().latest_conversation_role(session_id)

    def latest_conversation_tail(self, session_id: str) -> Optional[dict[str, Any]]:
        if not session_id:
            return None
        if getattr(self, "_aurora_primary", False):
            for m in reversed(self.get_messages(session_id, limit=25, latest=True)):
                if m.get("active", 1) and m.get("role") not in ("session_meta", "system"):
                    return {
                        "id": m.get("id"),
                        "role": m.get("role"),
                        "content": m.get("content"),
                        "display_kind": m.get("display_kind"),
                    }
            return None
        return super().latest_conversation_tail(session_id)

    def get_message_role(self, session_id: str, row_id: int) -> Optional[str]:
        if not session_id:
            return None
        if getattr(self, "_aurora_primary", False):
            for m in self.get_messages(session_id):
                if m.get("id") == int(row_id) and m.get("active", 1):
                    return m.get("role")
            return None
        return super().get_message_role(session_id, row_id)

    def archive_and_compact(
        self, session_id: str, compacted_messages: list[dict[str, Any]],
        model_config_patch: Optional[dict[str, Any]] = None, watermark: Optional[int] = None,
        lock_holder: Optional[str] = None, tail_count: int = 0,
        carried_messages: Optional[list[dict[str, Any]]] = None,
        covered_ids: Optional[list[int]] = None,
        unresolved_held: Optional[list[dict[str, Any]]] = None,
        held_for_cas: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        if getattr(self, "_aurora_primary", False):
            from hermes_state_compact_aurora import archive_and_compact_aurora
            return archive_and_compact_aurora(
                self, session_id, compacted_messages,
                model_config_patch=model_config_patch, watermark=watermark,
                lock_holder=lock_holder, tail_count=tail_count,
                carried_messages=carried_messages, covered_ids=covered_ids,
                unresolved_held=unresolved_held, held_for_cas=held_for_cas,
            )
        return super().archive_and_compact(
            session_id, compacted_messages, model_config_patch=model_config_patch,
            watermark=watermark, lock_holder=lock_holder, tail_count=tail_count,
            carried_messages=carried_messages, covered_ids=covered_ids,
            unresolved_held=unresolved_held, held_for_cas=held_for_cas,
        )

    def replace_messages(
        self, session_id: str, messages: list[dict[str, Any]], active_only: bool = False,
        archive_dropped: bool = False, reject_active_turn_lease: bool = False,
    ) -> None:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support replace_messages")
        super().replace_messages(
            session_id, messages, active_only=active_only, archive_dropped=archive_dropped,
            reject_active_turn_lease=reject_active_turn_lease,
        )

    def has_archived_messages(self, session_id: str) -> bool:
        if getattr(self, "_aurora_primary", False):
            return any(not m.get("active", 1) for m in self.get_messages(session_id, include_inactive=True))
        return super().has_archived_messages(session_id)

    def get_active_message_watermark(self, session_id: str) -> int:
        if not session_id:
            return 0
        if getattr(self, "_aurora_primary", False):
            msgs = self.get_messages(session_id, limit=1, latest=True)
            return int(msgs[-1]["id"]) if msgs and msgs[-1].get("id") is not None else 0
        return super().get_active_message_watermark(session_id)

    def set_user_message_content(
        self, session_id: str, row_id: int, content: Any,
        display_metadata: Optional[dict[str, Any]] = None,
    ) -> int:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support set_user_message_content")
        return super().set_user_message_content(session_id, row_id, content, display_metadata)

    def deactivate_message(self, session_id: str, row_id: int) -> int:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support deactivate_message")
        return super().deactivate_message(session_id, row_id)

    def resolve_active_row_id(self, session_id: str, row_id: int) -> Optional[int]:
        if not session_id or isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
            return None
        if getattr(self, "_aurora_primary", False):
            for m in self.get_messages(session_id):
                if m.get("id") == int(row_id) and m.get("active", 1):
                    return int(row_id)
            return None
        return super().resolve_active_row_id(session_id, row_id)

    def deactivate_messages_by_display_kind(self, session_id: str, display_kind: str) -> int:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support deactivate_messages_by_display_kind")
        return super().deactivate_messages_by_display_kind(session_id, display_kind)

    def display_message_count(self, session_id: str) -> int:
        if getattr(self, "_aurora_primary", False):
            sess = self.get_session(session_id)
            return int(sess.get("message_count") or 0) if sess else 0
        return super().display_message_count(session_id)

    def get_messages(
        self, session_id: str, include_inactive: bool = False, include_compacted: bool = False,
        limit: Optional[int] = None, offset: int = 0, latest: bool = False,
        after_id: Optional[int] = None, include_ancestors: bool = False,
    ) -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            if after_id is not None and include_compacted:
                raise ValueError("after_id is incompatible with include_compacted (deduped display reads use offset paging)")
            if after_id is not None and include_ancestors:
                raise ValueError("after_id is incompatible with include_ancestors (merged-lineage reads use offset paging)")
            from hermes_cli import aurora_sessions

            messages = []
            # Raw offsets are safe only when no visibility filtering can remove rows.
            page_offset = max(0, offset) if include_inactive and after_id is None else 0
            visible_to_skip = max(0, offset) if not include_inactive and after_id is None else 0
            # The API returns each latest page in chronological order; prepend older pages.
            # Use after_id cursor paging where offsets are ignored by the control plane.
            cursor = after_id
            latest_before_id = None
            while True:
                page_limit = 500 if limit is None else min(500, max(0, limit - len(messages)))
                if page_limit == 0:
                    break
                # Prefix scans must not issue one HTTP request per skipped visible row.
                if visible_to_skip:
                    page_limit = 500
                vis_kwargs: dict[str, bool] = {}
                if include_inactive:
                    vis_kwargs["include_inactive"] = True
                if include_compacted:
                    vis_kwargs["include_compacted"] = True
                res = aurora_sessions.get_messages(
                    session_id, profile_name=self._aurora_profile_name(), limit=page_limit,
                    offset=page_offset, order="latest" if latest else "oldest",
                    after_id=cursor, channel="all", include_ancestors=include_ancestors,
                    **vis_kwargs,
                )
                batch = list(res["messages"]) if res else []
                candidates = batch
                if latest and after_id is None:
                    # CP only supports a forward after_id cursor. Appends can shift
                    # descending offsets back over rows already visited (or even
                    # over new rows). Fence on the oldest raw ID seen, BEFORE
                    # visibility/offset counting, while advancing by the raw page
                    # length below. Under append-only growth offsets cannot skip
                    # older rows; overlap must not fill the requested visible limit.
                    # This keeps bounded tail reads without a full forward scan or
                    # assuming an undeployed before_id/snapshot API.
                    if latest_before_id is not None:
                        candidates = [m for m in batch if int(m["id"]) < latest_before_id]
                    if candidates:
                        latest_before_id = int(candidates[0]["id"])
                # Filter before counting so ``limit`` means N visible rows, as in SQLite.
                visible = [m for m in candidates if include_inactive or m.get("active", 1)
                           or (include_compacted and m.get("compacted", 0))]
                # Both offset and limit count visible rows, not raw API rows.
                skipped = min(visible_to_skip, len(visible))
                visible_to_skip -= skipped
                if latest and after_id is None:
                    visible = visible[:len(visible) - skipped]
                    if limit is not None:
                        visible = visible[-(limit - len(messages)):]
                    messages[0:0] = visible
                else:
                    visible = visible[skipped:]
                    if limit is not None:
                        visible = visible[:limit - len(messages)]
                    messages.extend(visible)
                if not batch or len(batch) < page_limit or (limit is not None and len(messages) >= limit):
                    break
                if after_id is not None:
                    cursor = int(batch[-1]["id"])
                else:
                    page_offset += len(batch)
            return messages
        return super().get_messages(
            session_id, include_inactive=include_inactive, include_compacted=include_compacted,
            limit=limit, offset=offset, latest=latest, after_id=after_id,
            include_ancestors=include_ancestors,
        )

    def find_pr_url_messages(self, session_ids: list[str]) -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            out: list[dict[str, Any]] = []
            for sid in (s for s in session_ids if s):
                for m in self.get_messages(sid, limit=500):
                    if m.get("role") == "tool" and "/pull/" in str(m.get("content") or ""):
                        out.append({"session_id": sid, "content": m.get("content")})
            return out
        return super().find_pr_url_messages(session_ids)

    def get_messages_around(self, session_id: str, around_message_id: int, window: int = 5) -> dict[str, Any]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            window = max(window, 0)
            data = _aurora.get_session_messages_around(
                session_id,
                row_id=int(around_message_id),
                limit=max(1, window * 2 + 1),
                profile_name=self._aurora_profile_name(),
            )
            if not data:
                return {"window": [], "messages_before": 0, "messages_after": 0}
            msgs = list(data.get("messages") or [])
            anchor_idx = next((i for i, m in enumerate(msgs) if int(m.get("id") or 0) == int(around_message_id)), None)
            if anchor_idx is None:
                return {"window": [], "messages_before": 0, "messages_after": 0}
            lo = max(0, anchor_idx - window)
            hi = min(len(msgs), anchor_idx + window + 1)
            return {
                "window": msgs[lo:hi],
                "messages_before": anchor_idx - lo,
                "messages_after": (hi - 1) - anchor_idx,
            }
        return super().get_messages_around(session_id, around_message_id, window=window)

    def resolve_resume_session_id(self, session_id: str) -> str:
        if not session_id or not getattr(self, "_aurora_primary", False):
            return super().resolve_resume_session_id(session_id)
        try:
            session_id = self.get_compression_tip(session_id) or session_id
        except Exception:
            logger.debug("Aurora get_compression_tip failed for %s", session_id, exc_info=True)
        from hermes_cli import aurora_sessions as _aurora

        current = session_id
        seen = {current}
        best = None
        for _ in range(32):
            sess = self.get_session(current)
            if sess and int(sess.get("message_count") or 0) > 0:
                best = current
            children = _aurora.list_child_sessions(current, profile_name=self._aurora_profile_name())
            valid = [
                c for c in children
                if not self._is_explicit_fork_child_row(c, include_reset=True)
                and not c.get("is_internal_child")
                and (c.get("source") or "") not in ("tool", "subagent")
            ]
            if not valid:
                break
            valid.sort(key=lambda c: (float(c.get("started_at") or 0.0), str(c.get("id") or "")), reverse=True)
            nxt = str(valid[0].get("id") or "")
            if not nxt or nxt in seen:
                break
            current = nxt
            seen.add(current)
        return best if best is not None else session_id

    def _fetch_conversation_rows(
        self, session_ids: list[str], active_clause: str, *, with_session_id: bool,
        with_compacted: bool = False,
    ):
        if not getattr(self, "_aurora_primary", False):
            return super()._fetch_conversation_rows(
                session_ids, active_clause, with_session_id=with_session_id,
                with_compacted=with_compacted,
            )
        from hermes_cli import aurora_sessions as _aurora

        rows: list[dict[str, Any]] = []
        only_active = (not with_compacted) and ("active = 1" in (active_clause or ""))
        for sid in session_ids:
            if not sid:
                continue
            rows.extend(self._aurora_session_conversation_rows(_aurora, sid, with_compacted, only_active))
        rows.sort(key=lambda r: int(r.get("id") or 0))
        return rows

    def _aurora_session_conversation_rows(
        self, aurora_mod: Any, sid: str, with_compacted: bool, only_active: bool,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        page_limit = 2000
        while True:
            conv_vis: dict[str, bool] = {}
            if with_compacted:
                conv_vis["include_compacted"] = True
            elif not only_active:
                conv_vis["include_inactive"] = True
            data = aurora_mod.get_messages(
                sid,
                profile_name=self._aurora_profile_name(),
                limit=page_limit,
                offset=offset,
                order="oldest",
                include_ancestors=False,
                **conv_vis,
            )
            if not data:
                break
            batch = data.get("messages") or ()
            for raw_msg in batch:
                row = aurora_mod.aurora_message_to_conversation_row(raw_msg, session_id=sid)
                if with_compacted and not (row["active"] or row["compacted"]):
                    continue
                if not with_compacted and only_active and not row["active"]:
                    continue
                out.append(row)
            if len(batch) < page_limit:
                break
            offset += len(batch)
        return out

    def conversation_revision(self, session_id: str, include_ancestors: bool = False) -> tuple:
        if not getattr(self, "_aurora_primary", False):
            return super().conversation_revision(session_id, include_ancestors=include_ancestors)
        ids = self._resume_lineage_ids(session_id) if include_ancestors else [session_id]
        total_count = 0
        max_id = 0
        rev_sum = 0
        for sid in ids:
            sess = self.get_session(sid)
            if sess:
                total_count += int(sess.get("message_count") or 0)
                rev_sum += int(sess.get("transcript_revision") or 0)
            tail = self.get_messages(sid, limit=1, latest=True)
            if tail and tail[-1].get("id") is not None:
                max_id = max(max_id, int(tail[-1]["id"]))
        return (tuple(ids), total_count, max_id, rev_sum)

    def get_resume_message_count(self, session_id: str, *, tip_only: bool = False) -> int:
        if not getattr(self, "_aurora_primary", False):
            return super().get_resume_message_count(session_id, tip_only=tip_only)
        session_ids, _ = self._resume_count_scope(session_id, tip_only)
        total = 0
        for sid in session_ids:
            sess = self.get_session(sid)
            if sess:
                total += int(sess.get("message_count") or 0)
        return total

    def assert_resume_safe(
        self, session_id: str, max_messages: Optional[int] = None, *, tip_only: bool = False,
    ) -> int:
        if not getattr(self, "_aurora_primary", False):
            return super().assert_resume_safe(session_id, max_messages=max_messages, tip_only=tip_only)
        from hermes_state import SessionResumeTooLargeError, resolved_max_resume_messages

        if max_messages is None:
            max_messages = resolved_max_resume_messages()
        if max_messages < 0:
            raise ValueError("max_messages must be non-negative")
        if max_messages == 0:
            return 0
        message_count = self.get_resume_message_count(session_id, tip_only=tip_only)
        if message_count > max_messages:
            raise SessionResumeTooLargeError(
                message_count, max_messages, scope="in its tip segment" if tip_only else "across its lineage",
            )
        return message_count

    def get_active_message_ids(self, session_id: str) -> list[int]:
        if getattr(self, "_aurora_primary", False):
            return [int(m["id"]) for m in self.get_messages(session_id) if m.get("active", 1) and m.get("id") is not None]
        return super().get_active_message_ids(session_id)

    def message_count(self, session_id: str | None = None) -> int:
        if getattr(self, "_aurora_primary", False):
            if session_id:
                sess = self.get_session(session_id)
                return int(sess.get("message_count") or 0) if sess else 0
            from hermes_cli import aurora_sessions as _aurora

            stats = _aurora.get_session_stats(profile_name=self._aurora_profile_name())
            return int(stats.get("messages") or 0)
        return super().message_count(session_id)

    def has_gateway_input_owner(self, session_id: str, owner: str) -> bool:
        if getattr(self, "_aurora_primary", False):
            for m in self.get_messages(session_id, limit=50, latest=True):
                meta = m.get("display_metadata")
                if isinstance(meta, dict) and meta.get("gateway_input_owner") == owner:
                    return True
            return False
        return super().has_gateway_input_owner(session_id, owner)

    def has_platform_message_id(self, session_id: str, platform_message_id: str) -> bool:
        if getattr(self, "_aurora_primary", False):
            # Retry dedupe only needs the recent window; never page the full transcript.
            return any(
                m.get("platform_message_id") == platform_message_id
                for m in self.get_messages(session_id, limit=100, latest=True)
            )
        return super().has_platform_message_id(session_id, platform_message_id)

    def latest_conversation_boundary(self, session_key: str, source: str) -> Optional[int]:
        if getattr(self, "_aurora_primary", False):
            return None
        return super().latest_conversation_boundary(session_key, source)

    def clear_messages(self, session_id: str) -> None:
        if getattr(self, "_aurora_primary", False):
            raise NotImplementedError("Aurora does not support clear_messages")
        super().clear_messages(session_id)
