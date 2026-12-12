"""Preflight restart values and plain destination storage before installation."""
from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from agent.context_compressor import ContextCompressor
from agent.update_checkpoint.runtime_values import content, validate_runtime


def validate_message(row: Any) -> None:
    if type(row) is not dict or type(row.get("role")) is not str or row["role"] not in {"user", "assistant", "tool", "system"}:
        raise ValueError("invalid message role")
    body = row.get("content")
    if not content(body) and not (row["role"] == "assistant" and body is None):
        raise ValueError("invalid message content")
    if "api_content" in row and row["api_content"] is not None and not content(row["api_content"]):
        raise ValueError("invalid message api content")
    if row["role"] == "tool" and (type(row.get("tool_call_id")) is not str or not row["tool_call_id"]):
        raise ValueError("invalid tool message identity")


def count(value: Any) -> bool:
    return type(value) is int and value >= 0


def validate_loop(loop: dict[str, Any]) -> None:
    if any(not content(loop[name]) for name in ("user_message", "original_user_message")):
        raise ValueError("invalid original request content")
    if loop["system_message"] is not None and type(loop["system_message"]) is not str:
        raise ValueError("invalid system message")
    if any(loop[name] is not None and type(loop[name]) is not str for name in
           ("_plugin_user_context", "_ext_prefetch_cache", "final_response", "_pending_verification_response")):
        raise ValueError("invalid optional loop text")
    counters = ("max_compression_attempts", "api_call_count", "codex_ack_continuations", "length_continue_retries",
                "restart_count", "_outer_error_count", "truncated_tool_call_retries", "compression_attempts")
    flags = ("_should_review_memory", "_preflight_compression_blocked", "interrupted", "failed",
             "_provider_overflow_recovery_pending", "_compression_timeout_exhausted", "_pending_verification_response_previewed")
    if any(not count(loop[name]) for name in counters) or any(type(loop[name]) is not bool for name in flags):
        raise ValueError("invalid loop counters or flags")
    if any(type(loop[name]) is not str or not loop[name] for name in ("effective_task_id", "turn_id")):
        raise ValueError("invalid original turn identity")
    if type(loop["active_system_prompt"]) is not str or type(loop["_turn_exit_reason"]) is not str:
        raise ValueError("invalid prompt or exit reason")
    messages, index = loop["messages"], loop["current_turn_user_idx"]
    if (type(messages) is not list or not messages or any(type(row) is not dict for row in messages)
            or type(index) is not int or not 0 <= index < len(messages) or messages[index].get("role") != "user"):
        raise ValueError("invalid original request position")
    for row in messages:
        validate_message(row)
    if messages[index].get("content") not in (loop["user_message"], loop["original_user_message"]):
        raise ValueError("original request anchor mismatch")
    pressure = loop["_last_preflight_pressure"]
    if pressure is not None and not count(pressure):
        raise ValueError("invalid preflight pressure")
    parts = loop["truncated_response_parts"]
    if type(parts) is not list or any(type(p) is not tuple or len(p) != 2 or type(p[0]) is not str or type(p[1]) is not bool for p in parts):
        raise ValueError("invalid truncated response")


def validate_agent(saved: dict[str, Any], loop: dict[str, Any]) -> set[str]:
    validate_runtime(saved)
    if not {"max_iterations", "tools"} <= saved.keys() or not count(saved["max_iterations"]):
        raise ValueError("missing iteration limit or tools")
    if loop["api_call_count"] > saved["max_iterations"]:
        raise ValueError("invalid consumed iterations")
    tools = saved["tools"]
    if type(tools) is not list:
        raise ValueError("invalid saved tools")
    names = []
    for tool in tools:
        if type(tool) is not dict or tool.get("type") != "function" or type(tool.get("function")) is not dict:
            raise ValueError("invalid saved tool schema")
        name = tool["function"].get("name")
        if type(name) is not str or not name:
            raise ValueError("invalid saved tool name")
        function = tool["function"]
        if ("parameters" in function and type(function["parameters"]) is not dict
                or "description" in function and type(function["description"]) is not str):
            raise ValueError("invalid saved tool schema body")
        names.append(name)
    if len(names) != len(set(names)):
        raise ValueError("duplicate saved tools")
    # These values directly select branches or replenish/relabel live bookkeeping.
    for key, value in saved.items():
        if key in {"_cached_system_prompt", "_cached_system_prompt_static", "ephemeral_system_prompt"}:
            if value is not None and type(value) is not str:
                raise ValueError("invalid saved system prompt")
        if key in {"compression_enabled", "_budget_exhausted_injected", "_budget_grace_call", "_turn_meter_enabled",
                   "_turn_user_intervened", "_iteration_budget_warning_injected", "_run_budget_wrapup_injected",
                   "_cache_disabled", "_cache_ttl_auto", "_use_prompt_caching", "_use_native_cache_layout",
                   "_stream_needs_break", "_is_user_initiated_turn", "_mute_post_response"}:
            if type(value) is not bool:
                raise ValueError(f"invalid saved flag: {key}")
        if key in {"session_api_calls", "_user_turn_count", "_turns_since_memory", "_iters_since_skill"}:
            if not count(value):
                raise ValueError(f"invalid saved counter: {key}")
    if "_current_turn_id" in saved and saved["_current_turn_id"] != loop["turn_id"]:
        raise ValueError("original turn identity mismatch")
    if "_persist_user_message_idx" in saved and saved["_persist_user_message_idx"] != loop["current_turn_user_idx"]:
        raise ValueError("original request position mismatch")
    return set(names)


def decoded_view(route: dict[str, Any], saved: dict[str, Any]) -> SimpleNamespace:
    if any(value is not None and type(value) is not str for key, value in route.items()
           if key in {"model", "provider", "requested_provider", "base_url", "api_mode"}):
        raise ValueError("invalid active route")
    return SimpleNamespace(**route, **saved)


def destination_storage(target: Any, names: set[str]) -> dict[str, Any]:
    """Only plain instance cells: no custom setter can fail mid-installation."""
    if target is None:
        raise ValueError("missing restart component")
    cells = getattr(target, "__dict__", None)
    if type(cells) is not dict or type(target).__setattr__ not in (object.__setattr__, SimpleNamespace.__setattr__):
        raise ValueError("unsupported restart destination")
    for name in names:
        descriptor = inspect.getattr_static(type(target), name, None)
        if hasattr(descriptor, "__set__"):
            raise ValueError(f"restart destination has a setter: {name}")
    return cells


def compressor_install(target: Any, saved: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map only the concrete compressor's known derived properties to raw cells.

    Never execute property setters on the live component. Compression itself is
    disabled for this codec; prepared compaction and brief policies are refused.
    """
    for name in ("context_length", "threshold_tokens"):
        if name in saved and not count(saved[name]):
            raise ValueError("invalid compressor limit")
    if "base_url" in saved:
        # Use the same credential route validation at the caller for both routes.
        url = saved["base_url"]
        if url is not None and type(url) is not str:
            raise ValueError("invalid compressor route")
    install = saved.copy()
    if type(target) is ContextCompressor:
        if target.prepared_compaction is not None or getattr(target, "_compaction_brief", None) is not None:
            raise ValueError("unsupported pending compressor state")
        for public, private in (("context_length", "_resolved_context_length"), ("threshold_tokens", "_threshold_tokens")):
            if public in install:
                install[private] = install.pop(public)
    elif type(target) is not SimpleNamespace:
        raise ValueError("unsupported compressor destination")
    return destination_storage(target, set(install)), install
