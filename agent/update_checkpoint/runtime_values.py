"""Closed schemas for values installed into a replacement generic-chat agent."""
from __future__ import annotations

import math
from typing import Any

BOOL_FIELDS = frozenset("""compression_enabled _reasoning_echo_flag _use_prompt_caching _use_native_cache_layout
_cache_disabled _cache_ttl_auto _budget_exhausted_injected _budget_grace_call _iteration_budget_warning_injected
_run_budget_wrapup_injected _turn_meter_enabled _turn_meter_cost_complete _request_pressure_anchored _stream_needs_break
_turn_user_intervened _is_user_initiated_turn _post_tool_empty_retried _handoff_echo_retried
_last_content_tools_all_housekeeping _mute_post_response""".split())
COUNT_FIELDS = frozenset("""max_iterations session_prompt_tokens session_completion_tokens session_total_tokens session_api_calls
session_input_tokens session_output_tokens session_cache_read_tokens session_cache_write_tokens session_reasoning_tokens
_user_turn_count _turns_since_memory _iters_since_skill _invalid_tool_retries _invalid_json_retries _empty_content_retries
_incomplete_scratchpad_retries _codex_incomplete_retries _codex_reasoning_only_streak _thinking_prefill_retries
_unicode_sanitization_passes _verification_stop_nudges _pre_verify_nudges _lsp_turn_end_notes""".split())
TEXT_FIELDS = frozenset("""_cached_system_prompt _cached_system_prompt_static ephemeral_system_prompt _turn_meter_request_id
_persist_user_message_platform_id _turn_display_kind _empty_response_retry_hint _last_content_with_tools _reused_response_text""".split())


def count(value: Any) -> bool:
    return type(value) is int and value >= 0


def number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def json_value(value: Any) -> bool:
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is list:
        return all(json_value(item) for item in value)
    return type(value) is dict and all(type(k) is str and json_value(v) for k, v in value.items())


def content(value: Any) -> bool:
    return type(value) is str or type(value) is list and bool(value) and all(type(item) is dict and json_value(item) for item in value)


def strings(value: Any, cls: type = list) -> bool:
    return type(value) is cls and all(type(item) is str for item in value)


def json_map(value: Any) -> bool:
    return type(value) is dict and json_value(value)


def usage(value: Any) -> bool:
    keys = {"prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"}
    return value is None or type(value) is dict and set(value) == keys and all(count(v) for v in value.values())


def anchor(value: Any) -> bool:
    if value is None:
        return True
    if type(value) is not dict or set(value) != {"prompt_tokens", "completion_tokens", "base_count", "base_last_role", "base_last_fp", "base_prefix_fp"}:
        return False
    return (count(value["prompt_tokens"]) and value["prompt_tokens"] > 0 and count(value["completion_tokens"])
            and count(value["base_count"]) and value["base_count"] > 0
            and (value["base_last_role"] is None or type(value["base_last_role"]) is str)
            and all(type(value[k]) is str and bool(value[k]) for k in ("base_last_fp", "base_prefix_fp")))


def author(value: Any) -> bool:
    if value is None:
        return True
    return (type(value) is dict and {"id", "name", "is_bot"} <= value.keys()
            and not value.keys() - {"id", "name", "is_bot", "hops"}
            and all(value[k] is None or type(value[k]) is str for k in ("id", "name"))
            and bool(value["id"] or value["name"]) and type(value["is_bot"]) is bool
            and ("hops" not in value or type(value["hops"]) is int and 1 <= value["hops"] <= 1000))


def tally(value: Any) -> bool:
    return (type(value) is dict and set(value) == {"attempted", "refused", "refused_names"}
            and count(value["attempted"]) and count(value["refused"]) and value["refused"] <= value["attempted"]
            and strings(value["refused_names"]) and len(value["refused_names"]) <= 5
            and len(value["refused_names"]) == len(set(value["refused_names"])))


def failed_mutations(value: Any) -> bool:
    if type(value) is not dict:
        return False
    for path, record in value.items():
        if (type(path) is not str or type(record) is not dict or set(record) != {"tool", "error_preview", "identity", "stat"}
                or any(type(record[k]) is not str for k in ("tool", "error_preview", "identity"))):
            return False
        stat = record["stat"]
        if stat is not None and not (type(stat) is tuple and len(stat) == 2 and all(count(v) for v in stat)):
            return False
    return True


def reasoning(value: Any) -> bool:
    return (value is None or json_map(value) and ("enabled" not in value or type(value["enabled"]) is bool)
            and ("effort" not in value or type(value["effort"]) is str))


VALIDATORS = {**{key: lambda v: type(v) is bool for key in BOOL_FIELDS},
              **{key: count for key in COUNT_FIELDS},
              **{key: lambda v: v is None or type(v) is str for key in TEXT_FIELDS},
              "max_tokens": lambda v: v is None or count(v) and v > 0,
              "reasoning_config": reasoning,
              "runtime_capabilities": lambda v: type(v) is dict and all(type(k) is str and type(x) is bool for k, x in v.items()),
              # Overrides merge after request assembly and may replace messages,
              # tools or route fields (including via provider-specific bodies).
              # The initial generic-chat checkpoint scope excludes them rather
              # than pretending arbitrary JSON is an immutable request schema.
              "request_overrides": lambda v: type(v) is dict and not v,
              "_cache_ttl": lambda v: v is None or type(v) is str and v in {"5m", "1h"},
              "tools": lambda v: type(v) is list and json_value(v),
              "enabled_toolsets": lambda v: v is None or strings(v), "disabled_toolsets": lambda v: v is None or strings(v),
              "_delegation_backend": lambda v: type(v) is str,
              "run_budget_seconds": lambda v: v is None or number(v) and v > 0,
              "_run_budget_started_at": lambda v: v is None or number(v),
              "_last_turn_usage": usage, "_usage_anchor": anchor, "_turn_base_usage_anchor": anchor,
              "_current_api_request_id": lambda v: type(v) is str,
              "session_estimated_cost_usd": number,
              "session_cost_status": lambda v: type(v) is str and v in {"actual", "estimated", "included", "unknown"},
              "session_cost_source": lambda v: type(v) is str,
              "_turn_file_mutation_paths": lambda v: strings(v, set), "_delivered_interim_texts": lambda v: strings(v, set),
              "_turn_failed_file_mutations": failed_mutations, "_turn_tool_tally": tally,
              "_persist_user_message_idx": count, "_persist_user_message_override": lambda v: v is None or content(v),
              "_persist_user_message_timestamp": lambda v: v is None or number(v), "_turn_author": author,
              "_current_turn_timestamp": number, "_current_turn_id": lambda v: type(v) is str and bool(v)}


def validate_runtime(saved: dict[str, Any]) -> None:
    # An absent value is not permission to inherit replacement-agent defaults.
    if set(saved) != set(VALIDATORS):
        raise ValueError("incomplete saved runtime fields")
    for key, value in saved.items():
        if not VALIDATORS[key](value):
            raise ValueError(f"invalid saved runtime value: {key}")
