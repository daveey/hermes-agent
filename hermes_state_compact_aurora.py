"""Aurora primary-mode in-place transcript compaction (``SessionDB.archive_and_compact``)."""

from __future__ import annotations

import logging
import time
from typing import Any, Optional
from urllib.parse import quote as _url_quote

from agent.message_metadata import stamp_message_uid
from hermes_state_identity import _tool_call_uid_map, _tool_call_uid_or_none, _uid_list
from hermes_state_messages import (
    CANONICAL_ROW,
    DB_ROW_SNAPSHOT,
    _coerce_timestamp,
    _parse_tool_calls,
)

logger = logging.getLogger(__name__)

_ROW_STATE_KEYS = ("_row_id", DB_ROW_SNAPSHOT, "timestamp")


def _serialize_compact_message(
    msg: dict[str, Any], *, message_timestamp: float
) -> dict[str, Any]:
    from hermes_cli.aurora_sessions import (
        _classify_channel,
        _merge_fidelity_meta,
        _serialize_content_for_cp,
    )

    role = str(msg.get("role") or "user")
    keep_reasoning = role == "assistant"
    serialized_content = _serialize_content_for_cp(msg.get("content"))
    display_kind = msg.get("display_kind")
    display_metadata = msg.get("display_metadata")
    channel = _classify_channel(role, serialized_content, display_kind)
    meta: dict[str, Any] = {"active": True, "compacted": False}
    if display_kind:
        meta["display_kind"] = display_kind
    if isinstance(display_metadata, dict) and display_metadata:
        meta["display_metadata"] = display_metadata
    if keep_reasoning and msg.get("reasoning"):
        meta["reasoning"] = msg["reasoning"]
    if keep_reasoning and msg.get("reasoning_content"):
        meta["reasoning_content"] = msg["reasoning_content"]
    platform_msg_id = msg.get("platform_message_id") or msg.get("message_id")
    if platform_msg_id:
        meta["platform_message_id"] = platform_msg_id
    if msg.get("observed"):
        meta["observed"] = True
    if msg.get("_compressed_summary"):
        meta["_compressed_summary"] = True
    if msg.get("display_order") is not None:
        meta["display_order"] = msg["display_order"]

    _merge_fidelity_meta(
        meta,
        reasoning_details=msg.get("reasoning_details") if keep_reasoning else None,
        codex_reasoning_items=msg.get("codex_reasoning_items") if keep_reasoning else None,
        codex_message_items=msg.get("codex_message_items") if keep_reasoning else None,
        api_content=msg.get("api_content"),
        effect_disposition=msg.get("effect_disposition"),
        tool_call_uids=_tool_call_uid_map(msg) or None,
        absorbed_message_uids=_uid_list(
            msg.get("_absorbed_message_uids", msg.get("absorbed_message_uids"))
        )
        or None,
        tool_call_uid=_tool_call_uid_or_none(msg),
    )

    body: dict[str, Any] = {
        "role": role,
        "channel": channel,
        "content": serialized_content,
        "created_at": message_timestamp,
        "metadata": meta,
    }
    if msg.get("message_uid"):
        body["message_uid"] = msg["message_uid"]
    if msg.get("tool_name") is not None:
        body["tool_name"] = msg["tool_name"]
    if msg.get("tool_call_id") is not None:
        body["tool_call_id"] = msg["tool_call_id"]
    tool_calls = _parse_tool_calls(msg.get("tool_calls"))
    if tool_calls is not None:
        body["tool_calls"] = tool_calls
    if msg.get("token_count") is not None:
        body["token_count"] = int(msg["token_count"])
    if msg.get("finish_reason") is not None:
        body["finish_reason"] = msg["finish_reason"]
    return body


def primary_compact_session(
    session_id: str,
    compacted_messages: list[dict[str, Any]],
    *,
    watermark: Optional[int] = None,
    tail_count: int = 0,
    rewind_ids: Optional[list[int]] = None,
    covered_ids: Optional[list[int]] = None,
    model_config_patch: Optional[dict[str, Any]] = None,
    profile_name: Optional[str] = None,
) -> dict[str, Any]:
    """Atomically compact a session transcript via Aurora control plane POST /compact."""
    from hermes_cli.aurora_sessions import (
        AuroraRuntimeRefusal,
        AuroraSessionsError,
        _get_client,
        _raise_if_refusal,
        _read_timeout,
        invalidate_session_cache,
    )

    body: dict[str, Any] = {
        "compacted_messages": compacted_messages,
        "tail_count": max(0, int(tail_count)),
        "rewind_ids": [int(rid) for rid in (rewind_ids or ())],
    }
    if watermark is not None:
        body["watermark"] = int(watermark)
    if covered_ids is not None:
        body["covered_ids"] = [int(cid) for cid in covered_ids]
    if model_config_patch is not None:
        body["model_config_patch"] = model_config_patch
    if profile_name:
        body["profile_name"] = profile_name

    path = f"/v1/sessions/{_url_quote(str(session_id), safe='')}/compact"
    try:
        resp = _get_client().post(path, json=body, timeout=max(30.0, _read_timeout()))
        _raise_if_refusal(resp)
        resp.raise_for_status()
        invalidate_session_cache(session_id)
        data = resp.json()
        if not isinstance(data, dict) or type(data.get("inserted")) is not int:
            raise ValueError("compact response missing integer inserted count")
        return data
    except AuroraRuntimeRefusal:
        raise
    except Exception as exc:
        raise AuroraSessionsError(f"POST {path} failed: {exc}") from exc


def _resolve_carried_rewind_ids(
    carried_messages: Optional[list[dict[str, Any]]],
) -> list[int]:
    ids: list[int] = []
    for msg in carried_messages or ():
        if not isinstance(msg, dict):
            continue
        rid = msg.get("_row_id")
        if isinstance(rid, int) and not isinstance(rid, bool) and rid > 0:
            ids.append(rid)
    return list(dict.fromkeys(ids))


def _assert_compression_lock(db: Any, session_id: str, lock_holder: Optional[str]) -> None:
    if lock_holder is None:
        return
    from hermes_state import SessionCompressionInProgressError

    with db._aurora_coord:
        rec = db._aurora_compression_locks.get(session_id)
        if (
            not rec
            or rec.get("holder") != lock_holder
            or float(rec.get("expires_at") or 0.0) <= time.time()
        ):
            raise SessionCompressionInProgressError(
                f"Compression lease for {session_id!r} lost before commit; refusing to publish a stale compaction"
            )


def archive_and_compact_aurora(
    db: Any,
    session_id: str,
    compacted_messages: list[dict[str, Any]],
    *,
    model_config_patch: Optional[dict[str, Any]] = None,
    watermark: Optional[int] = None,
    lock_holder: Optional[str] = None,
    tail_count: int = 0,
    carried_messages: Optional[list[dict[str, Any]]] = None,
    covered_ids: Optional[list[int]] = None,
    unresolved_held: Optional[list[dict[str, Any]]] = None,
    held_for_cas: Optional[list[dict[str, Any]]] = None,
) -> int:
    """Aurora primary-mode implementation of ``SessionDB.archive_and_compact``.

    Note on ``held_for_cas``: Aurora primary does not support in-place message content
    rewrites (``set_user_message_content`` / ``rewrite_pruned_rows`` raise
    ``NotImplementedError``), so the lease-less CAS fence is a no-op until Aurora adds
    in-place row rewrite endpoints.
    """
    _ = held_for_cas
    _assert_compression_lock(db, session_id, lock_holder)

    _absent = object()
    pre_state = [
        tuple(m.get(k, _absent) for k in _ROW_STATE_KEYS) if isinstance(m, dict) else None
        for m in compacted_messages
    ]

    def _restore() -> None:
        for msg, state in zip(compacted_messages, pre_state):
            if not isinstance(msg, dict) or state is None:
                continue
            msg.pop(CANONICAL_ROW, None)
            for key, value in zip(_ROW_STATE_KEYS, state):
                if value is _absent:
                    msg.pop(key, None)
                else:
                    msg[key] = value

    try:
        now_ts = time.time()
        batch_tool_index: dict[str, str] = {}
        serialized: list[dict[str, Any]] = []
        valid_dicts: list[dict[str, Any]] = []
        for msg in compacted_messages:
            if not isinstance(msg, dict):
                continue
            tool_calls = _parse_tool_calls(msg.get("tool_calls"))
            msg_ts = _coerce_timestamp(msg.get("timestamp"), now_ts)
            stamp_message_uid(msg)
            db._stamp_tool_call_uids(msg, tool_calls, batch_tool_index)
            msg["timestamp"] = msg_ts
            serialized.append(_serialize_compact_message(msg, message_timestamp=msg_ts))
            valid_dicts.append(msg)
            now_ts = max(now_ts, msg_ts) + 1e-6

        rewind_ids = _resolve_carried_rewind_ids(carried_messages)
        # Aurora cannot resolve id-less dicts against Postgres rows inside the commit txn,
        # so fall back to watermark whenever unresolved_held contains any dict. Filter
        # covered_ids to positive non-bool ints to match SQLite _proved_coverage.
        has_unresolved = any(isinstance(m, dict) for m in (unresolved_held or ()))
        if covered_ids is not None and not has_unresolved:
            effective_covered: Optional[list[int]] = list(
                dict.fromkeys(
                    cid for cid in covered_ids
                    if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0
                )
            )
        else:
            effective_covered = None

        # Re-verify lease right before network write (outside _aurora_coord lock).
        _assert_compression_lock(db, session_id, lock_holder)

        res = primary_compact_session(
            session_id,
            serialized,
            watermark=watermark,
            tail_count=tail_count,
            rewind_ids=rewind_ids,
            covered_ids=effective_covered,
            model_config_patch=model_config_patch,
            profile_name=db._aurora_profile_name(),
        )
        message_ids = res.get("message_ids")
        if not isinstance(message_ids, list):
            message_ids = []
        for idx, msg in enumerate(valid_dicts):
            msg.pop(CANONICAL_ROW, None)
            msg.pop(DB_ROW_SNAPSHOT, None)
            new_id = message_ids[idx] if idx < len(message_ids) else None
            if type(new_id) is int and new_id > 0:
                msg["_row_id"] = new_id
            else:
                msg.pop("_row_id", None)
        return int(res["inserted"])
    except BaseException:
        _restore()
        raise
