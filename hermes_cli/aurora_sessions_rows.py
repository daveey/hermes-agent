"""Row-conversion helpers between Aurora control-plane JSON and Hermes SQLite/Desktop shapes."""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any, Optional

_ACTIVE_WINDOW_S = 300.0

_LIFECYCLE_PREFIXES = (
    "[kanban]",
    "✔ [",
    "⏸ [",
    "❓ [",
    "[System]",
    "[chat-closeout]",
    "[session-repair]",
    "Canonical user decision",
    "[ASYNC DELEGATION BATCH COMPLETE",
)


def _iso_to_epoch(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        ts = float(val)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        try:
            return _iso_to_epoch(float(raw))
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _classify_channel(role: str, content: Any, display_kind: Optional[str]) -> str:
    if display_kind == "kanban_notice":
        return "lifecycle"
    if role == "user" and isinstance(content, str) and content.lstrip().startswith(_LIFECYCLE_PREFIXES):
        return "lifecycle"
    return "chat"


def _serialize_content_for_cp(content: Any) -> Optional[str]:
    if content is None:
        return None
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def aurora_session_to_desktop_row(
    raw: dict[str, Any], *, now: Optional[float] = None, full: bool = False
) -> dict[str, Any]:
    """Convert a control-plane ``/v1/sessions`` row into Hermes Desktop's exact JSON shape."""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    now_ts = time.time() if now is None else now
    started_ts = _iso_to_epoch(raw.get("started_at")) or 0.0
    last_active = _iso_to_epoch(raw.get("last_activity_at")) or started_ts
    ended_ts = _iso_to_epoch(raw.get("ended_at"))
    last_read_ts = _iso_to_epoch(raw.get("last_read_at"))
    profile_name = str(raw.get("profile_name") or "default")
    mc = meta.get("model_config") if isinstance(meta.get("model_config"), dict) else {}
    billing_provider = raw.get("billing_provider") or meta.get("billing_provider")
    model_provider = (
        raw.get("model_provider")
        or meta.get("model_provider")
        or (mc.get("provider") if isinstance(mc.get("provider"), str) and mc.get("provider") else None)
        or billing_provider
    )
    is_internal_child = bool(
        raw.get("is_internal_child")
        or raw.get("source") == "subagent"
        or meta.get("_delegate_from") is not None
        or mc.get("_delegate_from") is not None
    )

    row: dict[str, Any] = {
        "id": raw["id"],
        "lineage_id": raw.get("lineage_id") or raw["id"],
        "parent_session_id": raw.get("parent_session_id") or meta.get("parent_session_id"),
        "is_internal_child": is_internal_child,
        "_branched_from": meta.get("_branched_from") or mc.get("_branched_from"),
        "_reset_from": meta.get("_reset_from") or mc.get("_reset_from"),
        "source": raw.get("source") or "desktop",
        "created_source": raw.get("created_source") or meta.get("created_source"),
        "user_id": meta.get("user_id"),
        "session_key": meta.get("session_key"),
        "chat_id": meta.get("chat_id"),
        "chat_type": meta.get("chat_type"),
        "thread_id": meta.get("thread_id"),
        "display_name": meta.get("display_name"),
        "profile": profile_name,
        "profile_name": profile_name,
        "is_default_profile": profile_name == "default",
        "title": raw.get("title"),
        "title_source": raw.get("title_source") or meta.get("title_source"),
        "model": raw.get("model"),
        "model_provider": model_provider,
        "billing_provider": billing_provider,
        "cwd": raw.get("cwd"),
        "git_branch": raw.get("git_branch"),
        "git_repo_root": raw.get("git_repo_root") or meta.get("git_repo_root"),
        "started_at": started_ts,
        "ended_at": ended_ts,
        "end_reason": raw.get("end_reason") or meta.get("end_reason"),
        "last_active": last_active,
        "last_activity_at": last_active,
        "last_activity_description": meta.get("last_activity_description"),
        "last_activity_provenance": meta.get("last_activity_provenance"),
        "last_read_at": last_read_ts,
        "is_active": ended_ts is None and (now_ts - last_active) < _ACTIVE_WINDOW_S,
        "archived": bool(raw.get("archived")),
        "auto_archived": bool(meta.get("auto_archived")),
        "pinned": bool(raw.get("pinned")),
        "hidden": bool(raw.get("hidden")),
        "muted": bool(raw.get("muted")),
        "unread": last_read_ts is not None and last_active > last_read_ts,
        "message_count": int(raw.get("message_count") or 0),
        "tool_call_count": int(raw.get("tool_call_count") or meta.get("tool_call_count") or 0),
        "input_tokens": int(raw.get("input_tokens") or 0),
        "output_tokens": int(raw.get("output_tokens") or 0),
        "cache_read_tokens": int(meta.get("cache_read_tokens") or 0),
        "cache_write_tokens": int(meta.get("cache_write_tokens") or 0),
        "reasoning_tokens": int(meta.get("reasoning_tokens") or 0),
        "estimated_cost_usd": float(raw.get("estimated_cost_usd") or 0.0),
        "actual_cost_usd": meta.get("actual_cost_usd"),
        "preview": raw.get("preview") if raw.get("preview") is not None else (meta.get("preview") or ""),
        "outcome": raw.get("outcome") if raw.get("outcome") is not None else meta.get("outcome"),
        "runtime_revision": (
            int(raw["runtime_revision"])
            if raw.get("runtime_revision") is not None
            else int(meta.get("runtime_revision") or 0)
        ),
        "runtime_generation": (
            int(raw["runtime_generation"])
            if raw.get("runtime_generation") is not None
            else (int(meta["runtime_generation"]) if meta.get("runtime_generation") is not None else None)
        ),
        "transcript_revision": (
            int(raw["transcript_revision"])
            if raw.get("transcript_revision") is not None
            else int(meta.get("transcript_revision") or 0)
        ),
        "active_turn_state": raw.get("active_turn_state") or "idle",
        "transcript_s3_key": raw.get("transcript_s3_key"),
        "state_version": int(raw.get("state_version") or 1),
    }
    if full and "model_config" in meta:
        row["model_config"] = meta["model_config"]
    if full:
        for key in ("system_prompt", "origin_json", "transport_profile", "expiry_finalized",
                    "git_metadata_generation", "compression_failure_cooldown_until", "compression_failure_error",
                    "compression_fallback_streak", "compression_ineffective_count", "compression_recovery_deadline",
                    "compression_overload_streak"):
            if key in meta:
                row[key] = meta[key]
    return row


def aurora_message_to_desktop_row(
    raw: dict[str, Any], *, session_id: Optional[str] = None
) -> dict[str, Any]:
    """Convert a control-plane message row into the dict shape expected by _project_for_display."""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    ts = _iso_to_epoch(raw.get("created_at")) or 0.0
    msg: dict[str, Any] = {
        "id": int(raw["id"]),
        "session_id": raw.get("session_id") or session_id,
        "role": raw.get("role") or "user",
        "content": raw.get("content"),
        "tool_name": raw.get("tool_name"),
        "tool_call_id": raw.get("tool_call_id"),
        "tool_calls": raw.get("tool_calls"),
        "attachments": raw.get("attachments") or [],
        "token_count": raw.get("token_count"),
        "finish_reason": raw.get("finish_reason"),
        "timestamp": ts,
        "message_uid": raw.get("message_uid"),
        "channel": raw.get("channel") or "chat",
        "active": 1 if meta.get("active", True) else 0,
        "compacted": 1 if meta.get("compacted", False) else 0,
    }
    for key in ("display_kind", "display_metadata", "reasoning", "reasoning_content", "platform_message_id"):
        if key in meta and meta[key] is not None:
            msg[key] = meta[key]
    if meta.get("observed"):
        msg["observed"] = True
    if meta.get("_compressed_summary"):
        msg["_compressed_summary"] = True
    for extra_key in (
        "api_content", "effect_disposition", "reasoning_details",
        "codex_reasoning_items", "codex_message_items",
        "absorbed_message_uids", "tool_call_uids", "tool_call_uid",
        "display_order",
    ):
        if extra_key in meta and meta[extra_key] is not None:
            msg[extra_key] = meta[extra_key]
    return msg


def aurora_message_to_conversation_row(
    raw_or_desktop: dict[str, Any], *, session_id: Optional[str] = None
) -> dict[str, Any]:
    """Convert an Aurora message dict (raw or desktop-normalized) into the exact SQLite row dict
    expected by ``SessionDB._rows_to_conversation``, ``_dedupe_display_generations``, and
    ``agent.transcript_repair.transcript_row_snapshot``."""
    meta = raw_or_desktop.get("metadata") if isinstance(raw_or_desktop.get("metadata"), dict) else {}

    def _pick(key: str, default: Any = None) -> Any:
        if key in raw_or_desktop and raw_or_desktop[key] is not None:
            return raw_or_desktop[key]
        if key in meta and meta[key] is not None:
            return meta[key]
        return default

    def _as_json_text(val: Any) -> Optional[str]:
        if val is None or val == "":
            return None
        if isinstance(val, str):
            return val
        try:
            return json.dumps(val, ensure_ascii=False)
        except (TypeError, ValueError):
            return None

    content = _pick("content")
    if isinstance(content, (list, dict)):
        content = _as_json_text(content)
    ts = _pick("timestamp")
    if ts is None:
        ts = _iso_to_epoch(raw_or_desktop.get("created_at")) or 0.0
    row_id = _pick("id")
    active_raw = _pick("active", 1)
    compacted_raw = _pick("compacted", 0)
    return {
        "id": int(row_id) if row_id is not None else 0,
        "session_id": _pick("session_id") or session_id or "",
        "role": _pick("role") or "user",
        "content": content,
        "tool_call_id": _pick("tool_call_id"),
        "tool_calls": _as_json_text(_pick("tool_calls")),
        "tool_name": _pick("tool_name"),
        "effect_disposition": _pick("effect_disposition"),
        "finish_reason": _pick("finish_reason"),
        "reasoning": _pick("reasoning"),
        "reasoning_content": _pick("reasoning_content"),
        "reasoning_details": _as_json_text(_pick("reasoning_details")),
        "codex_reasoning_items": _as_json_text(_pick("codex_reasoning_items")),
        "codex_message_items": _as_json_text(_pick("codex_message_items")),
        "platform_message_id": _pick("platform_message_id"),
        "observed": 1 if _pick("observed") else 0,
        "_compressed_summary": 1 if _pick("_compressed_summary") else 0,
        "timestamp": float(ts or 0.0),
        "token_count": _pick("token_count"),
        "active": 1 if active_raw else 0,
        "compacted": 1 if compacted_raw else 0,
        "display_order": _pick("display_order"),
        "api_content": _pick("api_content"),
        "display_kind": _pick("display_kind"),
        "display_metadata": _as_json_text(_pick("display_metadata")),
        "message_uid": _pick("message_uid"),
        "absorbed_message_uids": _as_json_text(_pick("absorbed_message_uids")),
        "tool_call_uids": _as_json_text(_pick("tool_call_uids")),
        "tool_call_uid": _pick("tool_call_uid"),
    }
