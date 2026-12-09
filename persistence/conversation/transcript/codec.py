"""Stored transcript columns, parsing and replay-content normalization."""

from __future__ import annotations

import json
import logging
from persistence.conversation.message_rules import _sanitize_surrogates, coerce_epoch
from typing import Any
from persistence.conversation.transcript.ingress import sanitize_content_for_sql
from session_rules.turns import sanitize_context

logger = logging.getLogger("hermes_state")


def _json_or(raw: Any, fallback: Any, warning: str) -> Any:
    """``json.loads(raw)``; on failure log *warning* and return *fallback*."""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning(warning)
        return fallback


_MESSAGE_WRITE_COLUMNS = ('session_id', 'role', 'content', 'tool_call_id', 'tool_calls', 'tool_name', 'effect_disposition', 'timestamp', 'token_count', 'finish_reason', 'reasoning', 'reasoning_content', 'reasoning_details', 'codex_reasoning_items', 'codex_message_items', 'platform_message_id', 'observed', '_compressed_summary', 'active', 'api_content', 'display_kind', 'display_metadata', 'display_identity', 'message_uid', 'absorbed_message_uids', 'tool_call_uids', 'tool_call_uid')


_MESSAGE_SCHEMA_KEYS = frozenset(_MESSAGE_WRITE_COLUMNS) | {"id", "compacted", "display_order"}


_INVALID = object()


def _coerce_timestamp(value: Any, default: float) -> float:
    """Explicit message timestamp (datetime or number) or *default* when invalid or outside the sane
    epoch window — the write-side twin of the readers' ``coerce_epoch``: a bad row is never persisted."""
    result = coerce_epoch(value, field="message timestamp")
    if result is None:
        return default
    # SQLite reads both signed zero spellings back as 0.0. Hash the value
    # in that stored form so -0.0 and 0.0 retain the historical SQL/Python
    # identity equality.
    return 0.0 if result == 0.0 else result


def _parse_tool_calls(tool_calls: Any) -> Any:
    """tool_calls is a list (live agent) or JSON string (import/export); parse so json.dumps never double-encodes."""
    if not isinstance(tool_calls, str):
        return tool_calls
    try:
        return json.loads(tool_calls)
    except (json.JSONDecodeError, TypeError):
        return []


def _tool_calls_count(tool_calls: Any) -> int:
    return 0 if tool_calls is None else (len(tool_calls) if isinstance(tool_calls, list) else 1)


def _tool_calls_len(raw: Any, scalar: int = 0) -> int:
    """Count of a stored ``tool_calls`` column: list length, *scalar* for a truthy non-list, else 0."""
    parsed = _parse_tool_calls(raw)
    return len(parsed) if isinstance(parsed, list) else (scalar if parsed else 0)


def _scrub_surrogates(value: Any) -> Any:
    """Lone surrogates make sqlite3 raise UnicodeEncodeError and abort the whole write."""
    return _sanitize_surrogates(value) if isinstance(value, str) else value


_CONTENT_JSON_PREFIX = "\x00json:"


def _loaded_view_content(role: str, content: Any) -> Any:
    """Content as ``_rows_to_messages`` hands it to callers: user/assistant strings are sanitized and
    stripped on load, so a reloaded session's messages must be compared to rows through the same lens (and
    through the write's inline-image sanitizer, so a live message still carrying base64 matches its row)."""
    content = sanitize_content_for_sql(content)
    if role in {"user", "assistant"} and isinstance(content, str):
        return sanitize_context(content).strip()
    return content
