"""Aurora primary & write-through overrides for ``SessionSessionsMixin``."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable, Optional

from agent.session_activity import (
    ActivityProvenance,
    bound_activity_description,
    normalize_activity_provenance,
)


def _parse_model_config(raw: Any) -> dict[str, Any]:
    """Tolerant ``model_config`` decode: JSON text or dict -> dict copy; anything else -> {}."""
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def _session_insert_metadata(
    *,
    git_repo_root: str | None,
    user_id: str | None,
    session_key: Optional[str],
    chat_id: str | None,
    chat_type: str | None,
    thread_id: str | None,
    display_name: str | None,
    model_config: dict[str, Any] | None,
) -> dict[str, Any] | None:
    meta: dict[str, Any] = {}
    for k, v in (
        ("git_repo_root", git_repo_root), ("user_id", user_id), ("session_key", session_key),
        ("chat_id", chat_id), ("chat_type", chat_type), ("thread_id", thread_id),
        ("display_name", display_name),
    ):
        if v is not None:
            meta[k] = v
    parsed_mc = _parse_model_config(model_config)
    for marker in ("_delegate_from", "_branched_from", "_reset_from"):
        if parsed_mc.get(marker) is not None:
            meta[marker] = parsed_mc[marker]
    return meta or None


def _lineage_column_patch(column: str, value: Any) -> dict[str, Any]:
    if column in ("archived", "pinned", "hidden", "muted"):
        return {column: bool(value)}
    if column == "last_read_at":
        if value is None:
            return {"clear_last_read_at": True}
        return {"last_read_at": float(value)}
    return {}


def sync_end_session(db: Any, session_id: str, now_ts: float, end_reason: str) -> None:
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

    if is_aurora_sessions_enabled():
        sync_upsert_session(
            session_id,
            profile_name=db._aurora_profile_name(),
            ended_at=now_ts,
            metadata={"end_reason": end_reason},
        )


def sync_lineage_column(db: Any, ids: Any, column: str, value: Any) -> None:
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

    if not ids or not is_aurora_sessions_enabled():
        return
    patch = _lineage_column_patch(column, value)
    if not patch:
        return
    prof = db._aurora_profile_name()
    for sid in ids:
        sync_upsert_session(str(sid), profile_name=prof, **patch)


def sync_archived(db: Any, ids: Any, archived: bool) -> None:
    from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

    if not ids or not is_aurora_sessions_enabled():
        return
    prof = db._aurora_profile_name()
    for sid in ids:
        sync_upsert_session(str(sid), profile_name=prof, archived=bool(archived))


def sync_deleted_session(session_id: str) -> None:
    from hermes_cli.aurora_sessions import sync_delete_session

    sync_delete_session(session_id)


def sync_deleted_sessions(session_ids: Any) -> None:
    from hermes_cli.aurora_sessions import sync_delete_sessions

    sync_delete_sessions(session_ids)


class SessionSessionsAuroraMixin:
    """Aurora primary & write-through mixin placed ahead of ``SessionSessionsMixin`` in MRO."""

    def _insert_session_row(
        self, session_id: str, source: str, model: str | None = None,
        model_config: dict[str, Any] | None = None, system_prompt: str | None = None,
        user_id: str | None = None, session_key: Optional[str] = None,
        chat_id: str | None = None, chat_type: str | None = None, thread_id: str | None = None,
        parent_session_id: str | None = None, cwd: str | None = None,
        profile_name: Optional[str] = None, git_repo_root: str | None = None,
        origin_json: str | None = None, display_name: str | None = None,
        transport_profile: Optional[str] = None,
    ) -> None:
        meta = _session_insert_metadata(
            git_repo_root=git_repo_root, user_id=user_id, session_key=session_key,
            chat_id=chat_id, chat_type=chat_type, thread_id=thread_id,
            display_name=display_name, model_config=model_config,
        )
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            now_ts = time.time()
            primary_upsert_session(
                session_id,
                parent_session_id=parent_session_id,
                source=source,
                profile_name=self._aurora_profile_name(profile_name),
                model=model,
                cwd=cwd,
                started_at=now_ts,
                last_activity_at=now_ts,
                metadata=meta,
            )
            return
        super()._insert_session_row(
            session_id, source, model=model, model_config=model_config,
            system_prompt=system_prompt, user_id=user_id, session_key=session_key,
            chat_id=chat_id, chat_type=chat_type, thread_id=thread_id,
            parent_session_id=parent_session_id, cwd=cwd, profile_name=profile_name,
            git_repo_root=git_repo_root, origin_json=origin_json,
            display_name=display_name, transport_profile=transport_profile,
        )
        from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

        if is_aurora_sessions_enabled():
            now_ts = time.time()
            sync_upsert_session(
                session_id,
                parent_session_id=parent_session_id,
                source=source,
                profile_name=self._aurora_profile_name(profile_name),
                model=model,
                cwd=cwd,
                started_at=now_ts,
                last_activity_at=now_ts,
                metadata=meta,
            )

    def end_session(self, session_id: str, end_reason: str) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                ended_at=time.time(),
                metadata={"end_reason": end_reason},
            )
            return
        super().end_session(session_id, end_reason)

    def retire_undrained_queue_rows(self, session_id: str) -> int:
        if getattr(self, "_aurora_primary", False):
            return 0
        return super().retire_undrained_queue_rows(session_id)

    def reopen_session(self, session_id: str) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                clear_ended_at=True,
                last_activity_at=time.time(),
            )
            return
        super().reopen_session(session_id)
        from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

        if is_aurora_sessions_enabled():
            sync_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                clear_ended_at=True,
                last_activity_at=time.time(),
            )

    def update_session_cwd(
        self, session_id: str, cwd: str, git_branch: Optional[str] = None,
        git_repo_root: Optional[str] = None, replace_git_meta: bool = False,
    ) -> Optional[int]:
        if not session_id or not cwd:
            return None
        branch = (git_branch or "").strip()
        repo_root = (git_repo_root or "").strip()
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                cwd=cwd,
                git_branch=branch or None,
                metadata={"git_repo_root": repo_root} if repo_root else None,
            )
            return 1
        gen = super().update_session_cwd(
            session_id, cwd, git_branch=git_branch, git_repo_root=git_repo_root,
            replace_git_meta=replace_git_meta,
        )
        if gen is not None:
            from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

            if is_aurora_sessions_enabled():
                sync_upsert_session(
                    session_id,
                    profile_name=self._aurora_profile_name(),
                    cwd=cwd,
                    git_branch=branch or None,
                    metadata={"git_repo_root": repo_root} if repo_root else None,
                )
        return gen

    def publish_session_git_metadata(
        self, session_id: str, cwd: str, generation: int,
        git_branch: Optional[str] = None, git_repo_root: Optional[str] = None,
    ) -> bool:
        if getattr(self, "_aurora_primary", False):
            fields = [
                (col, val.strip())
                for col, val in (("git_branch", git_branch), ("git_repo_root", git_repo_root))
                if val and val.strip()
            ]
            if not fields:
                return False
            from hermes_cli.aurora_sessions import primary_upsert_session

            kwargs = dict(fields)
            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                cwd=cwd,
                git_branch=kwargs.get("git_branch"),
                metadata={"git_repo_root": kwargs["git_repo_root"]} if "git_repo_root" in kwargs else None,
            )
            return True
        return super().publish_session_git_metadata(
            session_id, cwd, generation, git_branch=git_branch, git_repo_root=git_repo_root,
        )

    def backfill_repo_roots(self, cwd_to_root: dict[str, str]) -> None:
        if getattr(self, "_aurora_primary", False):
            return
        super().backfill_repo_roots(cwd_to_root)

    def touch_session_activity(
        self, session_id: str, ts: Optional[float] = None, *,
        description: Optional[str] = None, provenance: Optional[ActivityProvenance] = None,
    ) -> None:
        if not session_id:
            return
        when = float(ts if ts is not None else time.time())
        meta = {
            "last_activity_description": bound_activity_description(description),
            "last_activity_provenance": normalize_activity_provenance(provenance).value,
        }
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                last_activity_at=when,
                metadata=meta,
            )
            return
        super().touch_session_activity(session_id, ts=when, description=description, provenance=provenance)
        from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

        if is_aurora_sessions_enabled():
            sync_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                last_activity_at=when,
                metadata=meta,
            )

    def update_session_meta(
        self, session_id: str, model_config_json: str, model: Optional[str] = None,
    ) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                model=model,
                metadata={"model_config": model_config_json},
            )
            return
        super().update_session_meta(session_id, model_config_json, model=model)

    def update_system_prompt(self, session_id: str, system_prompt: Optional[str]) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                metadata={"system_prompt": system_prompt},
            )
            return
        super().update_system_prompt(session_id, system_prompt)

    def update_session_tool_names(self, session_id: str, pin: Any) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                metadata={"tool_names": pin},
            )
            return
        super().update_session_tool_names(session_id, pin)

    def update_session_model(
        self, session_id: str, model: str, provider: Optional[str] = None, *,
        base_url: Optional[str] = None, api_mode: Optional[str] = None,
        clear_model_routing: bool = False,
    ) -> None:
        meta = {"billing_provider": provider, "model_provider": provider} if provider else None
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                model=model or None,
                metadata=meta,
            )
            return
        super().update_session_model(
            session_id, model, provider=provider, base_url=base_url,
            api_mode=api_mode, clear_model_routing=clear_model_routing,
        )
        from hermes_cli.aurora_sessions import is_aurora_sessions_enabled, sync_upsert_session

        if is_aurora_sessions_enabled():
            sync_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                model=model or None,
                metadata=meta,
            )

    def _write_model_config_patch(
        self, session_id: str, patch: dict[str, Any],
        sql: str = "UPDATE sessions SET model_config = ? WHERE id = ?",
        params: Optional[Callable[[Optional[str]], tuple]] = None,
    ) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            sess = self.get_session(session_id)
            if not sess:
                return
            cfg = _parse_model_config(sess.get("model_config"))
            for key, value in patch.items():
                if value is None:
                    cfg.pop(key, None)
                else:
                    cfg[key] = value
            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                metadata={"model_config": json.dumps(cfg) if cfg else None},
            )
            return
        super()._write_model_config_patch(session_id, patch, sql=sql, params=params)

    def seed_session_model_config(self, session_id: str, defaults: dict[str, Any]) -> None:
        if getattr(self, "_aurora_primary", False):
            if not session_id or not defaults:
                return
            sess = self.get_session(session_id)
            if not sess:
                return
            cfg = _parse_model_config(sess.get("model_config"))
            patch = {k: v for k, v in defaults.items() if k not in cfg and v is not None}
            if patch:
                self._write_model_config_patch(session_id, patch)
            return
        super().seed_session_model_config(session_id, defaults)

    def update_conversation_model_config_value(
        self, session_id: str, key: str, update: Callable[[Any], Any],
    ) -> Optional[str]:
        if getattr(self, "_aurora_primary", False):
            tip = self.get_compression_tip(session_id) or session_id
            sess = self.get_session(tip)
            if not sess:
                return None
            cfg = _parse_model_config(sess.get("model_config"))
            self._write_model_config_patch(tip, {key: update(cfg.get(key))})
            return tip
        return super().update_conversation_model_config_value(session_id, key, update)

    def session_ids_with_model_config_key(self, key: str) -> list[str]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            res = _aurora.list_sessions(
                profile_name=self._aurora_profile_name(),
                archived="include",
                include_hidden=True,
                include_pinned=False,
                include_children=True,
                order="created",
                limit=500,
                full=True,
            )
            return [
                r["id"] for r in (res.get("sessions") or ())
                if key in _parse_model_config(r.get("model_config"))
            ]
        return super().session_ids_with_model_config_key(key)

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions

            return aurora_sessions.get_session(session_id, profile_name=self._aurora_profile_name())
        return super().get_session(session_id)

    def get_session_list_row(self, session_id: str) -> Optional[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            return self.get_session(session_id)
        return super().get_session_list_row(session_id)

    def get_recent_session_model_route(self, session_id: str) -> Optional[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            sess = self.get_session(session_id)
            if not sess or not sess.get("model"):
                return None
            return {
                "model": sess.get("model"),
                "billing_provider": sess.get("billing_provider") or sess.get("model_provider") or "",
                "billing_base_url": None,
                "billing_mode": None,
                "api_call_count": 0,
            }
        return super().get_recent_session_model_route(session_id)

    def resolve_session_id(self, session_id_or_prefix: str) -> Optional[str]:
        if getattr(self, "_aurora_primary", False):
            row = self.get_session(session_id_or_prefix)
            return row["id"] if row else None
        return super().resolve_session_id(session_id_or_prefix)

    def backfill_null_session_profiles(self, profile_name: str) -> int:
        if getattr(self, "_aurora_primary", False):
            return 0
        return super().backfill_null_session_profiles(profile_name)

    def _set_lineage_column(
        self, column: str, session_id: str, value: Any, *, extra_set_sql: str = "",
    ) -> bool:
        if getattr(self, "_aurora_primary", False):
            patch = _lineage_column_patch(column, value)
            if not patch:
                return False
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(session_id, profile_name=self._aurora_profile_name(), **patch)
            return True
        return super()._set_lineage_column(column, session_id, value, extra_set_sql=extra_set_sql)

    def set_session_archived(self, session_id: str, archived: bool, *, notify: bool = True) -> bool:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_upsert_session

            primary_upsert_session(
                session_id,
                profile_name=self._aurora_profile_name(),
                archived=bool(archived),
            )
            return True
        return super().set_session_archived(session_id, archived, notify=notify)

    def list_sessions_rich(
        self, source: str | None = None, sources: list[str] | None = None,
        exclude_sources: list[str] | None = None, cwd_prefix: str | None = None,
        limit: int = 20, offset: int = 0, include_children: bool = False,
        min_message_count: int = 0, project_compression_tips: bool = True,
        order_by_last_active: bool = False, include_archived: bool = False,
        archived_only: bool = False, id_query: str | None = None,
        search_query: str | None = None, compact_rows: bool = False,
        include_pinned: bool = False, session_key: str | None = None,
        include_hidden: bool = False, include_subagents: bool = False,
        local_created_sources: Sequence[str] | None = None,
        workspace_key: str | None = None,
        exclude_source_pairs: list[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions

            archived_mode = "only" if archived_only else ("include" if include_archived else "exclude")
            res = aurora_sessions.list_sessions(
                profile_name=self._aurora_profile_name(),
                archived=archived_mode,
                order="last_activity" if order_by_last_active else "created",
                offset=offset,
                limit=limit,
                min_messages=max(0, int(min_message_count or 0)),
                source=source,
                sources=sources,
                exclude_sources=exclude_sources,
                cwd_prefix=cwd_prefix,
                include_hidden=include_hidden,
                include_pinned=include_pinned,
                include_children=include_children,
                include_subagents=include_subagents,
                full=not compact_rows,
            )
            return res["sessions"]
        return super().list_sessions_rich(
            source=source, sources=sources, exclude_sources=exclude_sources,
            cwd_prefix=cwd_prefix, limit=limit, offset=offset, include_children=include_children,
            min_message_count=min_message_count, project_compression_tips=project_compression_tips,
            order_by_last_active=order_by_last_active, include_archived=include_archived,
            archived_only=archived_only, id_query=id_query, search_query=search_query,
            compact_rows=compact_rows, include_pinned=include_pinned, session_key=session_key,
            include_hidden=include_hidden, include_subagents=include_subagents,
            local_created_sources=local_created_sources, workspace_key=workspace_key,
            exclude_source_pairs=exclude_source_pairs,
        )

    def _session_lineage_root_to_tip(self, session_id: str) -> list[str]:
        if not session_id:
            return [session_id]
        if getattr(self, "_aurora_primary", False):
            chain: list[str] = []
            current: Optional[str] = session_id
            while current and current not in chain and len(chain) < 100:
                chain.append(current)
                row = self.get_session(current)
                if row is None:
                    break
                current = row.get("parent_session_id")
            return list(reversed(chain)) or [session_id]
        return super()._session_lineage_root_to_tip(session_id)

    def search_sessions(
        self, source: str | Sequence[str] | None = None, limit: int = 20, offset: int = 0,
        workspace_key: str | None = None, local_created_sources: Sequence[str] | None = None,
        skip_launch_stubs: bool = False,
    ) -> list[dict[str, Any]]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            sources_list = [source] if isinstance(source, str) else (list(source) if source else None)
            res = _aurora.list_sessions(
                profile_name=self._aurora_profile_name(),
                archived="exclude",
                order="last_activity",
                sources=sources_list,
                cwd_prefix=workspace_key,
                min_messages=1 if skip_launch_stubs else 0,
                offset=offset,
                limit=limit,
                include_pinned=False,
            )
            return list(res.get("sessions") or [])
        return super().search_sessions(
            source=source, limit=limit, offset=offset, workspace_key=workspace_key,
            local_created_sources=local_created_sources, skip_launch_stubs=skip_launch_stubs,
        )

    def session_count(
        self, source: str | None = None, sources: list[str] | None = None,
        cwd_prefix: str | None = None, min_message_count: int = 0,
        include_archived: bool = False, archived_only: bool = False,
        exclude_children: bool = False, exclude_sources: list[str] | None = None,
        include_subagents: bool = False, local_created_sources: Sequence[str] | None = None,
        exclude_source_pairs: list[tuple[str, str]] | None = None,
    ) -> int:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions

            archived_mode = "only" if archived_only else ("include" if include_archived else "exclude")
            res = aurora_sessions.list_sessions(
                profile_name=self._aurora_profile_name(),
                archived=archived_mode,
                offset=0,
                limit=0,
                min_messages=max(0, int(min_message_count or 0)),
                source=source,
                sources=sources,
                exclude_sources=exclude_sources,
                cwd_prefix=cwd_prefix,
                include_children=not exclude_children,
                include_subagents=include_subagents,
            )
            return int(res["total"])
        return super().session_count(
            source=source, sources=sources, cwd_prefix=cwd_prefix,
            min_message_count=min_message_count, include_archived=include_archived,
            archived_only=archived_only, exclude_children=exclude_children,
            exclude_sources=exclude_sources, include_subagents=include_subagents,
            local_created_sources=local_created_sources, exclude_source_pairs=exclude_source_pairs,
        )

    def session_count_ge(self, n: int = 1) -> bool:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            res = _aurora.list_sessions(
                profile_name=self._aurora_profile_name(),
                archived="include",
                include_hidden=True,
                include_pinned=False,
                include_children=True,
                limit=max(1, int(n)),
            )
            return int(res.get("total") or len(res.get("sessions") or ())) >= n
        return super().session_count_ge(n)

    def session_count_by_source(
        self, *, include_archived: bool = False, archived_only: bool = False,
        exclude_children: bool = False,
    ) -> dict[str, int]:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            stats = _aurora.get_session_stats(profile_name=self._aurora_profile_name())
            return {str(k): int(v) for k, v in (stats.get("by_source") or {}).items()}
        return super().session_count_by_source(
            include_archived=include_archived, archived_only=archived_only,
            exclude_children=exclude_children,
        )

    def delete_session(
        self, session_id: str, sessions_dir: Optional[Path] = None,
        expected_delete_ids: Optional[list[str]] = None,
        expected_display_messages: Optional[dict[str, list[dict[str, Any]]]] = None,
        exclude_active_write_guards: bool = False,
        include_compression_chain: bool = False,
    ) -> bool:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_delete_session

            return primary_delete_session(session_id)
        return super().delete_session(
            session_id, sessions_dir=sessions_dir, expected_delete_ids=expected_delete_ids,
            expected_display_messages=expected_display_messages,
            exclude_active_write_guards=exclude_active_write_guards,
            include_compression_chain=include_compression_chain,
        )

    def discard_unadmitted_session(self, session_id: str) -> bool:
        if getattr(self, "_aurora_primary", False):
            return self.delete_session(session_id)
        return super().discard_unadmitted_session(session_id)

    def delete_session_if_empty(self, session_id: str, sessions_dir: Optional[Path] = None) -> bool:
        if getattr(self, "_aurora_primary", False):
            sess = self.get_session(session_id)
            if not sess or sess.get("title") or int(sess.get("message_count") or 0) > 0:
                return False
            from hermes_cli import aurora_sessions as _aurora

            if _aurora.list_child_sessions(session_id, profile_name=self._aurora_profile_name(), limit=1):
                return False
            return self.delete_session(session_id, sessions_dir=sessions_dir)
        return super().delete_session_if_empty(session_id, sessions_dir=sessions_dir)

    def delete_sessions(
        self, session_ids: list[str], sessions_dir: Optional[Path] = None,
        exclude_active_write_guards: bool = False, skipped_ids: Optional[list[str]] = None,
        include_compression_chain: bool = False,
    ) -> int:
        if getattr(self, "_aurora_primary", False):
            unique_ids = list({sid for sid in session_ids or () if isinstance(sid, str) and sid})
            if not unique_ids:
                return 0
            from hermes_cli.aurora_sessions import primary_delete_session

            return sum(1 for sid in unique_ids if primary_delete_session(sid))
        return super().delete_sessions(
            session_ids, sessions_dir=sessions_dir,
            exclude_active_write_guards=exclude_active_write_guards,
            skipped_ids=skipped_ids, include_compression_chain=include_compression_chain,
        )

    def count_empty_sessions(self) -> int:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            return _aurora.count_empty_sessions(profile_name=self._aurora_profile_name())
        return super().count_empty_sessions()

    def delete_empty_sessions(self, sessions_dir: Optional[Path] = None) -> int:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            return _aurora.delete_empty_sessions(profile_name=self._aurora_profile_name())
        return super().delete_empty_sessions(sessions_dir=sessions_dir)
