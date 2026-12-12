"""Test-only tagged-cell codec for the fake CP wire (the production SQLite-cell codec was retired)."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re

from persistence.aurora._worker_graph_rows import bad


def scalar(value):
    try:
        if type(value) is not list or len(value) != 2:
            raise ValueError('cell shape')
        tag, raw = value
        if tag == 'null' and raw is None:
            return None
        if type(raw) is not str:
            raise ValueError('cell spelling')
        if tag == 'text':
            raw.encode('utf-8', errors='strict')
            return raw
        if tag == 'integer' and re.fullmatch(r'0|-?[1-9][0-9]*', raw):
            result = int(raw)
            if -(2**63) <= result < 2**63:
                return result
        elif tag == 'real':
            result = float.fromhex(raw)
            if not math.isnan(result) and result.hex() == raw:
                return result
        elif tag == 'blob':
            result = base64.b64decode(raw, validate=True)
            if base64.b64encode(result).decode('ascii') == raw:
                return result
    except (ValueError, TypeError, UnicodeError, OverflowError) as exc:
        raise bad() from exc
    raise bad()


def cell(value):
    if value is None:
        return ['null', None]
    if type(value) is str:
        return ['text', value]
    if type(value) is int:
        return ['integer', str(value)]
    if type(value) is float and not math.isnan(value):
        return ['real', value.hex()]
    if type(value) is bytes:
        return ['blob', base64.b64encode(value).decode('ascii')]
    raise bad()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


COLUMNS = (
    'id', 'runtime_revision', 'runtime_generation', 'source', 'created_source', 'user_id', 'session_key', 'chat_id',
    'chat_type', 'thread_id', 'display_name', 'origin_json', 'expiry_finalized', 'model', 'model_config',
    'system_prompt', 'system_prompt_hash', 'parent_session_id', 'started_at', 'ended_at', 'end_reason',
    'message_count', 'tool_call_count', 'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens',
    'reasoning_tokens', 'cwd', 'git_branch', 'git_repo_root', 'git_metadata_generation', 'billing_provider',
    'billing_base_url', 'billing_mode', 'estimated_cost_usd', 'actual_cost_usd', 'cost_status', 'cost_source',
    'pricing_version', 'title', 'title_source', 'last_activity_at', 'last_activity_description',
    'last_activity_provenance', 'api_call_count', 'handoff_state', 'handoff_platform', 'handoff_error',
    'compression_failure_cooldown_until', 'compression_failure_error', 'compression_fallback_streak',
    'compression_ineffective_count', 'compression_recovery_deadline', 'compression_overload_streak', 'profile_name',
    'transport_profile', 'rewind_count', 'archived', 'auto_archived', 'pinned', 'hidden', 'last_read_at',
    'tool_names', 'transcript_revision', 'prompt_cache_clock',
)


def row(sid, order=1, **changes):
    return dict.fromkeys(COLUMNS) | dict(id=sid, source_row_order=order, source='cli', started_at=1700000000.,
        message_count=0, archived=0, hidden=0) | changes
