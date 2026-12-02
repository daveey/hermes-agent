"""Aurora primary & write-through overrides for ``SessionSessionsMixin``."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable, Optional

from agent.session_activity import (
    ActivityProvenance,
    bound_activity_description,
    normalize_activity_provenance,
)

logger = logging.getLogger(__name__)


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
            active_turn_state="idle",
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

    def _active_turn_state_for_insert(
        self,
        session_id: str,
        parent_session_id: str | None = None,
        *,
        is_compression_child: bool = False,
    ) -> Optional[str]:
        """Return ``'running'`` if this process already holds an unexpired turn lease for the session."""
        now = time.time()
        candidates = [session_id]
        if is_compression_child and parent_session_id:
            candidates.append(parent_session_id)
            key_fn = getattr(self, "_session_turn_lease_key", None)
            if callable(key_fn):
                try:
                    root = key_fn(parent_session_id)
                    if root and root not in candidates:
                        candidates.append(root)
                except Exception:  # health: allow BLE001 -- best-effort lineage lookup must not block row insert
                    logger.debug("Aurora turn-lease lineage key lookup failed for %s", parent_session_id, exc_info=True)
        leases = getattr(self, "_aurora_turn_leases", None)
        if leases is not None:
            coord = getattr(self, "_aurora_coord", None)
            coord_path = getattr(coord, "path", None)
            if coord is not None and (coord_path is None or coord_path.exists()):
                with coord:
                    for key in candidates:
                        rec = leases.get(key)
                        if rec and float(rec.get("expires_at") or 0.0) > now:
                            rec["session_id"] = session_id
                            leases[key] = rec
                            return "running"
            elif coord is None and leases:
                lock = getattr(self, "_lock", None)
                if lock is not None:
                    with lock:
                        for key in candidates:
                            rec = leases.get(key)
                            if rec and float(rec.get("expires_at") or 0.0) > now:
                                rec["session_id"] = session_id
                                leases[key] = rec
                                return "running"
                else:
                    for key in candidates:
                        rec = leases.get(key)
                        if rec and float(rec.get("expires_at") or 0.0) > now:
                            rec["session_id"] = session_id
                            leases[key] = rec
                            return "running"
        if not getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import is_aurora_sessions_enabled

            owner_fn = getattr(self, "session_turn_lease_owner", None)
            if is_aurora_sessions_enabled() and callable(owner_fn):
                for key in candidates:
                    try:
                        owner = owner_fn(key)
                    except Exception:  # health: allow BLE001 -- best-effort SQLite lease probe on write-through
                        logger.debug("SQLite turn-lease probe failed for %s", key, exc_info=True)
                        continue
                    if owner and float(owner.get("expires_at") or 0.0) > now:
                        return "running"
        return None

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
        is_compression_child = bool(
            parent_session_id
            and source not in ("subagent", "tool")
            and not any(k in (meta or {}) for k in ("_delegate_from", "_branched_from", "_reset_from"))
        )
        turn_state = self._active_turn_state_for_insert(
            session_id, parent_session_id, is_compression_child=is_compression_child,
        )
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_ensure_session

            now_ts = time.time()
            meta = dict(meta or {})
            # The ensure endpoint atomically keeps non-null creation metadata and
            # resolves config/flattened-lineage precedence in the same transaction.
            # Never emulate it with an existence read followed by an ordinary PUT.
            meta.update({k: v for k, v in (("system_prompt", system_prompt), ("origin_json", origin_json),
                         ("transport_profile", transport_profile), ("model_config", model_config))
                         if v is not None})
            primary_ensure_session(
                session_id,
                parent_session_id=parent_session_id,
                source=source,
                profile_name=self._aurora_profile_name(profile_name),
                model=model,
                cwd=cwd,
                started_at=now_ts,
                last_activity_at=now_ts,
                active_turn_state=turn_state,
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
                active_turn_state=turn_state,
                metadata=meta,
            )

    def end_session(self, session_id: str, end_reason: str) -> None:
        if getattr(self, "_aurora_primary", False):
            from hermes_cli.aurora_sessions import primary_update_lifecycle_state

            primary_update_lifecycle_state(
                session_id, "end", ended_at=time.time(), end_reason=end_reason,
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
            from hermes_cli.aurora_sessions import primary_update_lifecycle_state

            result = primary_update_lifecycle_state(
                session_id, "cwd", cwd=cwd, git_branch=branch or None,
                git_repo_root=repo_root or None, replace_git_meta=replace_git_meta,
            )
            if not result["updated"]:
                return None
            generation = (result["session"].get("metadata") or {}).get("git_metadata_generation")
            if type(generation) is not int or generation < 1:
                from hermes_cli.aurora_sessions import AuroraSessionsError
                raise AuroraSessionsError("lifecycle-state cwd response missing committed generation")
            return generation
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
            from hermes_cli.aurora_sessions import primary_update_lifecycle_state

            valid = isinstance(generation, int) and not isinstance(generation, bool) and generation >= 1
            if not valid or not session_id or not cwd:
                return False
            return primary_update_lifecycle_state(
                session_id, "git_metadata", cwd=cwd, generation=generation, **dict(fields),
            )["updated"]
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

    @staticmethod
    def _aurora_patch_existing_metadata(session_id: str, metadata: dict[str, Any]) -> bool:
        """Merge ``metadata`` into an EXISTING session row; never create one.

        Uses the control plane's generic ``PATCH /v1/sessions/{id}``, which locks the
        exact row (``FOR UPDATE``), merges metadata server-side and answers 404
        "Session <id> not found" for a missing row. That is a no-op here (a deleted
        session must stay deleted), never a PUT upsert and never GET-then-PUT. Any
        other failure, including a route-level 404, still raises.
        """
        import httpx
        from urllib.parse import quote
        from hermes_cli import aurora_sessions as cp

        try:
            resp = cp._get_client().patch(
                f"/v1/sessions/{quote(str(session_id), safe='')}",
                json={"metadata": metadata}, timeout=cp._read_timeout(),
            )
            if resp.status_code == 404:
                try:
                    detail = resp.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                if detail == f"Session {session_id} not found":
                    return False
            cp._raise_if_refusal(resp)
            resp.raise_for_status()
            cp.invalidate_session_cache(session_id)
            return True
        except cp.AuroraRuntimeRefusal:
            raise
        except httpx.HTTPError as exc:
            raise cp.AuroraSessionsError(f"PATCH /v1/sessions/{session_id} failed: {exc}") from exc

    def clear_session_activity_labels(self, session_id: str) -> None:
        if getattr(self, "_aurora_primary", False):
            if session_id:
                self._aurora_patch_existing_metadata(session_id, {
                    "last_activity_description": None, "last_activity_provenance": None})
            return
        return super().clear_session_activity_labels(session_id)

    def set_expiry_finalized(self, session_id: str, finalized: bool = True) -> None:
        if getattr(self, "_aurora_primary", False):
            if session_id:
                self._aurora_patch_existing_metadata(
                    session_id, {"expiry_finalized": int(bool(finalized))})
            return
        return super().set_expiry_finalized(session_id, finalized)

    def find_session_by_origin(self, *, platform: str, chat_id: str,
                               thread_id: Optional[str] = None, user_id: Optional[str] = None) -> Optional[str]:
        if not getattr(self, "_aurora_primary", False):
            return super().find_session_by_origin(platform=platform, chat_id=chat_id,
                                                  thread_id=thread_id, user_id=user_id)
        if not platform or chat_id in (None, ""):
            return None
        from hermes_cli import aurora_sessions
        rows = []
        offset = 0
        while True:
            page = aurora_sessions.list_sessions(
                profile_name=self._aurora_profile_name(), archived="include", include_hidden=True,
                include_children=True, include_subagents=True, include_pinned=False,
                order="created", offset=offset, limit=500, full=True,
            )
            batch = page["sessions"]
            rows.extend(r for r in batch if str(r.get("source") or "").lower() == platform.lower()
                        and r.get("session_key") is not None and r.get("chat_id") == str(chat_id)
                        and r.get("ended_at") is None
                        and (thread_id is None or str(r.get("thread_id") or "") == str(thread_id)))
            if not batch or offset + len(batch) >= page["total"]:
                break
            offset += len(batch)
        rows.sort(key=lambda r: r.get("started_at") or 0, reverse=True)
        if not rows:
            return None
        if user_id:
            exact = [r for r in rows if str(r.get("user_id") or "") == str(user_id)]
            if exact:
                return str(exact[0]["id"])
            if len(rows) > 1:
                return None
        elif len({str(r.get("user_id") or "").strip() for r in rows} - {""}) > 1:
            return None
        return str(rows[0]["id"])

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
            client_filter = bool(session_key or search_query or workspace_key or id_query or local_created_sources or exclude_source_pairs)
            rows = []
            pinned_extras: list[dict[str, Any]] = []
            page_offset = 0 if client_filter else offset
            page_limit = 500 if client_filter else limit
            while True:
                # The control plane backfills off-page pinned rows onto the offset-zero response only; they
                # are not part of the LIMIT/OFFSET window, so only the first request asks for them.
                backfill_pins = include_pinned and page_offset == 0
                res = aurora_sessions.list_sessions(
                    profile_name=self._aurora_profile_name(),
                    archived=archived_mode,
                    order="last_activity" if order_by_last_active else "created",
                    offset=page_offset,
                    limit=page_limit,
                    min_messages=max(0, int(min_message_count or 0)),
                    source=source,
                    sources=sources,
                    exclude_sources=exclude_sources,
                    cwd_prefix=cwd_prefix,
                    include_hidden=include_hidden,
                    include_pinned=backfill_pins if client_filter else include_pinned,
                    include_children=include_children,
                    include_subagents=include_subagents,
                    full=not compact_rows,
                )
                page = res["sessions"]
                advance = len(page)
                if client_filter and backfill_pins:
                    # Advance by the ordinary window only; the trailing rows are pinned backfill.
                    advance = min(len(page), page_limit, max(0, int(res["total"])))
                    pinned_extras = page[advance:]
                    page = page[:advance]
                rows.extend(page)
                if not client_filter or not advance or page_offset + advance >= res["total"]:
                    break
                page_offset += advance
            if pinned_extras:
                seen_ids = {row["id"] for row in rows}
                rows.extend(row for row in pinned_extras if row["id"] not in seen_ids)
            if session_key:
                rows = [row for row in rows if row.get("session_key") == session_key]
            if id_query:
                rows = [row for row in rows if id_query.lower() in row["id"].lower()]
            if workspace_key:
                prefix = workspace_key.rstrip("/\\") or workspace_key
                rows = [row for row in rows if row.get("git_repo_root") == prefix or (
                    not row.get("git_repo_root") and (
                        row.get("cwd") == prefix or str(row.get("cwd") or "").startswith(prefix + "/")
                    ))]
            if local_created_sources:
                rows = [row for row in rows if row.get("source") != "local" or row.get("created_source") in local_created_sources]
            if exclude_source_pairs:
                rows = [row for row in rows if (row.get("source"), row.get("created_source")) not in exclude_source_pairs]
            if search_query:
                # Message content is matched server-side by one bounded /v1/sessions/search call (never a
                # per-session transcript download); id/title/preview match on the listed rows.
                needle = search_query.lower()
                content_hits = {str(hit.get("session_id") or hit.get("id")) for hit in aurora_sessions.search_sessions(
                    search_query, profile_name=self._aurora_profile_name(), source=source, sources=sources,
                    exclude_sources=exclude_sources, limit=100)}
                rows = [row for row in rows if row["id"] in content_hits or any(
                    needle in str(row.get(key) or "").lower() for key in ("id", "title", "preview"))]
            return rows[offset:offset + limit] if client_filter else rows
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

    def _aurora_guarded_ids(self, ids: Sequence[str]) -> set:
        """Ids protected by a live host-local turn lease or compression lock (aurora-coordination.db),
        mirroring ``_guarded_ids``: dead-holder and lapsed (outside post-wake grace) rows do not guard."""
        from hermes_state import _compression_lock_holder_process_is_dead
        from hermes_state_wake_grace import lapsed_row_reclaimable
        now = time.time()
        guarded = set()
        for sid in ids:
            lease = self.session_turn_lease_owner(sid)
            if lease and not lapsed_row_reclaimable(lease.get("holder", ""), lease.get("expires_at", 0.0), now):
                guarded.add(sid)
                continue
            with self._aurora_coord:
                lock = self._aurora_compression_locks.get(sid)
            if lock and lock.get("expires_at", 0.0) >= now and not _compression_lock_holder_process_is_dead(lock.get("holder", "")):
                guarded.add(sid)
        return guarded

    def _aurora_compression_lineage(self, session_ids: Sequence[str]) -> list[str]:
        """Both-direction compression-continuation closure (same edge as ``_expand_compression_lineage``:
        parent ended with reason 'compression'; child not a branch/reset/delegate/tool session)."""
        from hermes_cli import aurora_sessions as _aurora

        def continuation(child: dict[str, Any]) -> bool:
            cfg = _parse_model_config(child.get("model_config"))
            # A base-era writer stored the markers flattened beside (not inside) model_config; the decoded
            # row surfaces those as top-level _branched_from/_reset_from and is_internal_child (delegate).
            return (str(child.get("source") or "") != "tool"
                    and not child.get("is_internal_child")
                    and child.get("_branched_from") is None and child.get("_reset_from") is None
                    and not any(k in cfg for k in ("_branched_from", "_delegate_from", "_reset_from")))

        seen: list[str] = []
        frontier = [sid for sid in session_ids if sid]
        while frontier and len(seen) < 1000:
            sid = frontier.pop()
            if sid in seen:
                continue
            row = self.get_session(sid)
            if row is None:
                continue
            seen.append(sid)
            parent_id = row.get("parent_session_id")
            if parent_id and continuation(row):
                parent = self.get_session(parent_id)
                if parent and parent.get("end_reason") == "compression":
                    frontier.append(parent_id)
            if row.get("end_reason") == "compression":
                frontier.extend(c["id"] for c in _aurora.list_child_sessions(
                    sid, profile_name=self._aurora_profile_name(), limit=500) if continuation(c))
        return seen

    def _aurora_delete_session_and_handoff(self, session_id: str) -> bool:
        """Retire coordination only after the control plane confirms deletion.

        Missing rows, refused deletes and HTTP errors are not proof that this
        caller deleted the session. Leave their handoffs alone. In particular,
        never hold the host-local SQLite transaction across control-plane HTTP.
        """
        from hermes_cli.aurora_sessions import primary_delete_session

        if not primary_delete_session(session_id):
            return False
        with self._aurora_coord:
            self._aurora_handoffs.pop(session_id, None)
        return True

    def delete_session(
        self, session_id: str, sessions_dir: Optional[Path] = None,
        expected_delete_ids: Optional[list[str]] = None,
        expected_display_messages: Optional[dict[str, list[dict[str, Any]]]] = None,
        exclude_active_write_guards: bool = False,
        include_compression_chain: bool = False,
    ) -> bool:
        if getattr(self, "_aurora_primary", False):
            from hermes_state_errors import SessionActiveWriteGuardError

            if include_compression_chain and expected_delete_ids is None and expected_display_messages is None:
                return self.delete_sessions(
                    [session_id], sessions_dir=sessions_dir,
                    exclude_active_write_guards=exclude_active_write_guards,
                    include_compression_chain=True,
                ) > 0
            if not self.get_session(session_id):
                return False
            # Until the control plane exposes an atomic snapshot-guarded delete, never
            # silently degrade snapshot-guarded deletion into an unconditional DELETE.
            if expected_delete_ids is not None and set(expected_delete_ids) != {session_id}:
                return False
            if expected_display_messages is not None and any(
                self.get_messages(sid) != expected for sid, expected in expected_display_messages.items()
            ):
                return False
            if expected_delete_ids is not None or expected_display_messages is not None:
                raise NotImplementedError("Aurora snapshot-guarded delete requires a transactional control-plane endpoint")
            # Turn leases / compression locks are host-local (aurora-coordination.db), so honour them here.
            if exclude_active_write_guards and self._aurora_guarded_ids([session_id]):
                raise SessionActiveWriteGuardError(
                    f"session '{session_id}' has an active turn lease or compression lock")
            return self._aurora_delete_session_and_handoff(session_id)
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

            existing = [sid for sid in unique_ids if self.get_session(sid)]
            scopes = {sid: (self._aurora_compression_lineage([sid]) if include_compression_chain else [sid])
                      for sid in existing}
            if exclude_active_write_guards:
                # A guard on any chain member keeps its selected root (a torn chain would resurface).
                active = {sid for sid, scope in scopes.items() if self._aurora_guarded_ids(scope)}
                existing = [sid for sid in existing if sid not in active]
                if skipped_ids is not None:
                    skipped_ids.extend(sorted(active))
            deleted = 0
            removed: set = set()
            for sid in existing:
                hit = False
                for member in scopes[sid]:
                    if member in removed:
                        hit = hit or member == sid
                        continue
                    if self._aurora_delete_session_and_handoff(member):
                        removed.add(member)
                        hit = hit or member == sid
                deleted += int(hit)
            return deleted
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
