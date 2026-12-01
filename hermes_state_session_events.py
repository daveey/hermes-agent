"""Sideband ``session_events`` persistence and SQL image sanitization for ``SessionDB``."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Optional

_INLINE_DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{1024,}")
_LARGE_BASE64_IMAGE_URL_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{1024,}$")
_DB_IMAGE_PART_TYPES = frozenset({"image_url", "image", "input_image"})


def sanitize_content_for_sql(content: Any) -> Any:
    """Never store raw base64 PNG/image data URIs inside ``state.db`` ``messages.content``.

    Keeps ``@image:/path`` text references intact while stripping large inline ``data:image/...``
    base64 payloads; small mock stubs without ``@image:`` stay unchanged for structural tests.
    """
    if isinstance(content, str):
        if "data:image/" in content and ";base64," in content:
            return _INLINE_DATA_URI_RE.sub("[screenshot]", content)
        return content
    if not isinstance(content, list):
        return content
    has_image_ref = any(
        isinstance(p, dict) and p.get("type") == "text" and "@image:" in str(p.get("text", ""))
        for p in content
    )
    has_large_b64 = False
    has_data_uri = False
    for p in content:
        if not isinstance(p, dict) or p.get("type") not in _DB_IMAGE_PART_TYPES:
            continue
        url = p.get("image_url")
        raw_url = url.get("url") if isinstance(url, dict) else (url if isinstance(url, str) else "")
        if not isinstance(raw_url, str) and isinstance(p.get("source"), dict):
            raw_url = str(p["source"].get("data") or "")
        if isinstance(raw_url, str) and raw_url.startswith("data:image/"):
            has_data_uri = True
            if _LARGE_BASE64_IMAGE_URL_RE.match(raw_url.strip()):
                has_large_b64 = True
    if not (has_data_uri and (has_image_ref or has_large_b64)):
        return content
    out: list[str] = []
    for p in content:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            txt = str(p.get("text", ""))
            if "data:image/" in txt and ";base64," in txt:
                txt = _INLINE_DATA_URI_RE.sub("[screenshot]", txt)
            out.append(txt)
        elif p.get("type") in _DB_IMAGE_PART_TYPES and not has_image_ref:
            out.append("[screenshot]")
    return "\n".join(out) if out else None


class SessionEventsMixin:
    """Non-transcript sideband event storage (``session_events``) for interactive sessions."""

    INTERACTIVE_SESSION_SOURCES = frozenset({"tui", "desktop", "cli", "local", "gui", "electron", "macos", "web"})
    AUTOMATED_SESSION_SOURCES = frozenset({
        "cron", "kanban", "subagent", "worker", "oneshot", "tool", "webhook", "api_server", "bot_room", "a2a",
    })

    @staticmethod
    def _interactive_sideband_mode_enabled() -> bool:
        try:
            from hermes_cli.config import load_config

            cfg = load_config() or {}
            kb = cfg.get("kanban") if isinstance(cfg, dict) else None
            if isinstance(kb, dict):
                if kb.get("wake_interactive_chats") is True:
                    return False
                mode = str(kb.get("interactive_notice_mode") or "").strip().lower()
                if mode == "sideband":
                    return True
        except (ImportError, OSError, ValueError, TypeError):
            return False
        return False

    def is_interactive_session(self, session_id: str) -> bool:
        """True when ``session_id`` is a human-facing interactive session (TUI/Desktop/CLI/local)."""
        if not session_id:
            return False
        if getattr(self, "_aurora_primary", False):
            row = self.get_session(session_id)
        else:
            try:
                with self._read_ctx() as conn:
                    row = conn.execute(
                        "SELECT source, created_source, session_key FROM sessions WHERE id = ? LIMIT 1",
                        (session_id,),
                    ).fetchone()
            except sqlite3.Error:
                return False
        if row is None:
            return False
        src = str(row["source"] or "").strip().lower()
        created = str(row["created_source"] or "").strip().lower()
        skey = str(row["session_key"] or "").strip().lower()
        if src == "gui":
            src = "desktop"
        if created == "gui":
            created = "desktop"
        if src in self.AUTOMATED_SESSION_SOURCES:
            return False
        if src == "local" and created in self.AUTOMATED_SESSION_SOURCES:
            return False
        if skey.startswith(("cron:", "kanban:", "worker:", "bot-chat:", "a2a:")):
            return False
        return src in self.INTERACTIVE_SESSION_SOURCES or created in self.INTERACTIVE_SESSION_SOURCES

    def should_route_notice_to_sideband(self, session_id: str) -> bool:
        """True when automated notices for ``session_id`` belong in ``session_events`` instead of ``role='user'``."""
        if not self._interactive_sideband_mode_enabled():
            return False
        return self.is_interactive_session(session_id)

    def append_session_event(
        self,
        session_id: str,
        event_kind: str,
        content: str = "",
        metadata: Optional[dict[str, Any]] = None,
        *,
        created_at: Optional[float] = None,
    ) -> int:
        """Record an automated sideband notice/event in ``session_events`` (never ``messages`` ``role='user'``)."""
        ts = float(created_at if created_at is not None else time.time())
        meta = dict(metadata) if isinstance(metadata, dict) else None
        meta_json = json.dumps(meta, ensure_ascii=False) if meta is not None else None
        notice_id = str(meta.get("notice_id") or "") if meta else ""
        keys = [str(k) for k in (meta.get("kanban_event_keys") or ()) if k] if meta else []
        if getattr(self, "_aurora_primary", False):
            return 0

        def _do(conn):
            if event_kind == "kanban_notice" and (notice_id or keys):
                from hermes_state_common import _NOTICE_BY_ID_SQL
                from hermes_state_notice_keys import existing_notice

                existing = existing_notice(conn, session_id, notice_id, keys, _NOTICE_BY_ID_SQL)
                if existing is not None:
                    return int(existing[0])
            cur = conn.execute(
                "INSERT INTO session_events (session_id, event_kind, content, metadata_json, created_at, acknowledged) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (session_id, str(event_kind or "system_notice"), str(content or ""), meta_json, ts),
            )
            return int(cur.lastrowid)

        return int(self._execute_write(_do))

    def get_session_events(
        self,
        session_id: str,
        *,
        event_kind: Optional[str] = None,
        after_id: int = 0,
        limit: int = 200,
        include_ancestors: bool = True,
    ) -> list[dict[str, Any]]:
        """Read non-transcript sideband events recorded for ``session_id`` (optionally across compression lineage)."""
        if getattr(self, "_aurora_primary", False):
            from hermes_cli import aurora_sessions as _aurora

            data = _aurora.get_session_events(
                session_id,
                event_kind=event_kind,
                after_id=after_id,
                limit=limit,
                include_ancestors=include_ancestors,
                profile_name=self._aurora_profile_name(),
            )
            return list((data or {}).get("events") or [])
        from hermes_state_sessions import _LINEAGE_CTE_SQL

        params: list[Any] = []
        if include_ancestors:
            sql = _LINEAGE_CTE_SQL + " SELECT id, session_id, event_kind, content, metadata_json, created_at, acknowledged FROM session_events WHERE session_id IN (SELECT id FROM lineage)"
            params.extend([session_id, session_id])
        else:
            sql = "SELECT id, session_id, event_kind, content, metadata_json, created_at, acknowledged FROM session_events WHERE session_id = ?"
            params.append(session_id)
        if event_kind:
            sql += " AND event_kind = ?"
            params.append(event_kind)
        if after_id and after_id > 0:
            sql += " AND id > ?"
            params.append(int(after_id))
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        with self._read_ctx() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            raw_meta = row["metadata_json"]
            meta = None
            if isinstance(raw_meta, str) and raw_meta:
                try:
                    meta = json.loads(raw_meta)
                except ValueError:
                    meta = None
            out.append({
                "id": int(row["id"]),
                "session_id": row["session_id"],
                "event_kind": row["event_kind"],
                "content": row["content"],
                "metadata": meta,
                "created_at": float(row["created_at"]),
                "acknowledged": bool(row["acknowledged"]),
            })
        return out

    def ack_session_events(
        self,
        session_id: str,
        *,
        event_ids: Optional[list[int]] = None,
        upto_id: Optional[int] = None,
    ) -> int:
        """Mark sideband events as acknowledged."""
        if getattr(self, "_aurora_primary", False):
            return 0
        def _do(conn):
            if event_ids:
                ids = [int(i) for i in event_ids]
                cur = conn.execute(
                    "UPDATE session_events SET acknowledged = 1 WHERE session_id = ? AND id IN ("
                    + ",".join("?" * len(ids)) + ")",
                    (session_id, *ids),
                )
                return int(cur.rowcount)
            if upto_id is not None:
                cur = conn.execute(
                    "UPDATE session_events SET acknowledged = 1 WHERE session_id = ? AND id <= ?",
                    (session_id, int(upto_id)),
                )
                return int(cur.rowcount)
            cur = conn.execute(
                "UPDATE session_events SET acknowledged = 1 WHERE session_id = ? AND acknowledged = 0",
                (session_id,),
            )
            return int(cur.rowcount)

        return int(self._execute_write(_do))

    @staticmethod
    def _find_existing_message_id(
        conn, session_id: str, role: str, uid_val: Optional[str],
        platform_message_id: Optional[str], sub_id: Any,
    ) -> Optional[int]:
        del uid_val, platform_message_id
        if role == "user" and isinstance(sub_id, str) and sub_id:
            existing = conn.execute(
                "SELECT id FROM messages WHERE session_id = ? AND role = 'user' "
                "AND json_extract(display_metadata, '$.submission_id') = ? AND active = 1 LIMIT 1",
                (session_id, sub_id),
            ).fetchone()
            if existing is not None:
                return int(existing[0])
        return None

    def kanban_notice_keys_delivered(self, session_id: str, keys: Any) -> set[str]:
        """Which of ``keys`` (``"<board>:<event id>"``) already have a kanban notice row anywhere in this
        session's compression lineage across both transcript notices and ``session_events``. [daveey]"""
        wanted = {str(k) for k in keys or () if k}
        if not wanted:
            return set()
        if getattr(self, "_aurora_primary", False):
            return set()
        from hermes_state_sessions import _LINEAGE_CTE_SQL
        with self._read_ctx() as conn:
            rows = conn.execute(
                _LINEAGE_CTE_SQL + " SELECT DISTINCT j.value FROM messages m, "
                "json_each(json_extract(m.display_metadata, '$.kanban_event_keys')) j "
                "WHERE m.session_id IN (SELECT id FROM lineage) AND m.display_kind = 'kanban_notice' "
                "AND json_valid(m.display_metadata) "
                "UNION "
                "SELECT DISTINCT j.value FROM session_events e, "
                "json_each(json_extract(e.metadata_json, '$.kanban_event_keys')) j "
                "WHERE e.session_id IN (SELECT id FROM lineage) AND e.event_kind = 'kanban_notice' "
                "AND json_valid(e.metadata_json)",
                (session_id, session_id),
            ).fetchall()
        return wanted & {str(r[0]) for r in rows}
