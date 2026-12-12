"""Explicit post-tool loop DTO; it carries state, never execution permission.

The caller must hold the original request's current Postgres authority before
capture/restore and independently prove the completed batch durable. This codec
cannot authorize dispatch, stop a process or publish a checkpoint by itself.
"""
from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from agent.iteration_budget import IterationBudget
from agent.tool_guardrails import ToolCallGuardrailController
from agent.update_checkpoint.guard import validate_guard
from agent.update_checkpoint.todo import capture_todo, restore_todo
from agent.update_checkpoint.validation import compressor_install, decoded_view, destination_storage, validate_agent, validate_loop, validate_message
from agent.update_checkpoint.values import decode, encode

# Per-iteration SDK objects, callbacks, locks and credentials are deliberately absent.
LOOP_FIELDS = (
    "user_message", "system_message", "original_user_message", "effective_task_id", "turn_id",
    "_should_review_memory", "_plugin_user_context", "_ext_prefetch_cache", "messages",
    "active_system_prompt", "current_turn_user_idx", "_preflight_compression_blocked",
    "max_compression_attempts", "api_call_count", "final_response", "interrupted", "failed",
    "codex_ack_continuations", "length_continue_retries", "restart_count", "_outer_error_count",
    "truncated_tool_call_retries", "truncated_response_parts", "compression_attempts",
    "_last_preflight_pressure", "_provider_overflow_recovery_pending", "_compression_timeout_exhausted",
    "_turn_exit_reason", "_pending_verification_response", "_pending_verification_response_previewed",
)
ROUTE_FIELDS = ("model", "provider", "requested_provider", "base_url", "api_mode")
ROUTING_FIELDS = ("providers_allowed", "providers_ignored", "providers_order", "provider_sort",
                  "provider_require_parameters", "provider_data_collection", "openrouter_min_coding_score", "_ollama_num_ctx")
AGENT_FIELDS = (
    "max_iterations", "max_tokens", "reasoning_config", "runtime_capabilities", "request_overrides", "compression_enabled",
    "_reasoning_echo_flag", "_use_prompt_caching", "_use_native_cache_layout", "_cache_disabled",
    "_cache_ttl", "_cache_ttl_auto", "_cached_system_prompt", "_cached_system_prompt_static",
    "ephemeral_system_prompt", "tools", "enabled_toolsets", "disabled_toolsets", "_delegation_backend",
    "_budget_exhausted_injected", "_budget_grace_call", "_iteration_budget_warning_injected",
    "run_budget_seconds", "_run_budget_started_at", "_run_budget_wrapup_injected",
    "_turn_meter_enabled", "_turn_meter_cost_complete", "_turn_meter_request_id", "_last_turn_usage",
    "_usage_anchor", "_turn_base_usage_anchor", "_request_pressure_anchored", "_current_api_request_id",
    "session_prompt_tokens", "session_completion_tokens", "session_total_tokens", "session_api_calls",
    "session_input_tokens", "session_output_tokens", "session_cache_read_tokens", "session_cache_write_tokens",
    "session_reasoning_tokens", "session_estimated_cost_usd", "session_cost_status", "session_cost_source",
    "_turn_file_mutation_paths", "_turn_failed_file_mutations", "_delivered_interim_texts",
    "_stream_needs_break", "_turn_user_intervened", "_turn_tool_tally", "_user_turn_count",
    "_turns_since_memory", "_iters_since_skill", "_is_user_initiated_turn", "_persist_user_message_idx",
    "_persist_user_message_override", "_persist_user_message_timestamp", "_persist_user_message_platform_id",
    "_turn_author", "_turn_display_kind", "_current_turn_timestamp", "_current_turn_id",
    "_invalid_tool_retries", "_invalid_json_retries", "_empty_content_retries",
    "_incomplete_scratchpad_retries", "_codex_incomplete_retries", "_codex_reasoning_only_streak",
    "_thinking_prefill_retries", "_post_tool_empty_retried", "_handoff_echo_retried",
    "_empty_response_retry_hint", "_last_content_with_tools", "_last_content_tools_all_housekeeping",
    "_reused_response_text", "_mute_post_response", "_unicode_sanitization_passes",
    "_verification_stop_nudges", "_pre_verify_nudges", "_lsp_turn_end_notes",
)
GUARD_FIELDS = (
    "config", "_exact_failure_counts", "_same_tool_failure_sigs", "_progress_since_failure", "_no_progress",
    "_successful_streak_sig", "_successful_streak_result", "_successful_streak_count", "_halt_decision",
    "_identical_streak_sig", "_identical_streak_result_hash", "_identical_streak_count",
    "_identical_streak_first_call_id", "_call_history", "_persisted_result_paths",
    "_turn_web_search_count", "_turn_subagent_count",
)
COMPRESSOR_FIELDS = ("model", "provider", "base_url", "api_mode", "context_length", "threshold_tokens")
_KEYS = {"version", "phase", "session_id", "route", "loop", "agent", "history", "budget", "guard", "compressor", "meter_elapsed", "todo"}


def _selected(obj: Any, names: tuple[str, ...]) -> dict[str, Any]:
    return {name: getattr(obj, name) for name in names if hasattr(obj, name)}


def _route(agent: Any) -> dict[str, Any]:
    from agent.chat_completion_helpers import _provider_preferences_for_agent
    routing = {key: getattr(agent, key, None) for key in ROUTING_FIELDS}
    effective = _provider_preferences_for_agent(SimpleNamespace(model=agent.model, **routing))
    return {**_selected(agent, ROUTE_FIELDS), "routing": routing, "effective_preferences": effective,
            "prefill_messages": getattr(agent, "prefill_messages", None)}


def _credential_free_route(agent: Any) -> None:
    url = urlsplit(getattr(agent, "base_url", "") or "")
    if url.username or url.password or url.query:
        raise ValueError("credential-bearing base URL cannot be checkpointed")
    overrides = getattr(agent, "request_overrides", None) or {}
    if not isinstance(overrides, dict) or set(overrides) & {"extra_headers", "headers", "api_key", "access_token"}:
        raise ValueError("credential-bearing request overrides cannot be checkpointed")


_APPROVAL_MARK = re.compile(r'"status"\s*:\s*"pending_approval"|"approval_pending"\s*:\s*true')


def _approval_pending(content: Any) -> bool:
    """A guard's pending-approval envelope is an open human ask, not a completed result.

    Matched textually so executor-appended hints/notices after the JSON cannot hide it;
    a false positive only refuses an optional cut.
    """
    return bool(_APPROVAL_MARK.search(content if type(content) is str else json.dumps(content)))


def _check_boundary(agent: Any, state: Any, *, budget: IterationBudget | None = None) -> None:
    _credential_free_route(agent)
    if (state.moa_config or state.pending_moa_prepared_request or state.failed or state.interrupted
            or getattr(agent, "_interrupt_requested", False) or getattr(agent, "_turn_user_intervened", False)
            or getattr(agent, "_pending_turn_meter", None) is not None
            or getattr(agent, "_incremental_persistence_failed", False)
            or getattr(agent, "_compression_adoption_failed", False)):
        raise ValueError("turn is not at a restorable post-tool boundary")
    if agent.api_mode != "chat_completions":
        raise ValueError("UPDATE codec currently supports generic chat completions only")
    if getattr(agent, "compression_enabled", False):
        raise ValueError("compression runtime restart codec is not yet supported")
    if getattr(agent, "_held_transforms", None) or getattr(agent, "_hold_stream", False):
        raise ValueError("held transforms cannot be checkpointed")
    from agent.context_pruning.runtime import prune_pending
    if prune_pending(agent):
        raise ValueError("uncommitted context prune cannot be checkpointed")
    messages = state.messages
    if type(messages) is not list or any(type(row) is not dict for row in messages):
        raise ValueError("invalid completed transcript")
    last_assistant = next((i for i in range(len(messages) - 1, -1, -1)
                           if messages[i].get("role") == "assistant"), None)
    if last_assistant is None:
        raise ValueError("completed tool batch required")
    calls = messages[last_assistant].get("tool_calls") or []
    if type(calls) is not list or any(type(call) is not dict for call in calls):
        raise ValueError("invalid tool calls")
    for call in calls:
        fn = call.get("function")
        if (type(fn) is not dict or type(fn.get("name")) is not str or not fn["name"]
                or type(fn.get("arguments")) is not str):
            raise ValueError("invalid completed tool call")
    ids = [call.get("id") for call in calls]
    results = messages[last_assistant + 1:]
    if (last_assistant <= state.current_turn_user_idx or not ids or any(not isinstance(item, str) or not item for item in ids) or len(set(ids)) != len(ids)
            or len(results) != len(ids) or any(row.get("role") != "tool" for row in results)
            or any(type(row.get("tool_call_id")) is not str for row in results)
            or sorted(row["tool_call_id"] for row in results) != sorted(ids)):
        raise ValueError("complete matched tool batch required")
    if any(type(row.get("content")) not in (str, list) for row in results):
        raise ValueError("invalid completed tool content")
    if any(_approval_pending(row.get("content")) for row in messages[state.current_turn_user_idx + 1:] if row.get("role") == "tool"):
        raise ValueError("pending human approval cannot be checkpointed")
    # execute_code-only rounds deliberately refund their iteration; do not
    # mistake that valid zero for permission to refund an ordinary tool round.
    if ({call["function"]["name"] for call in calls} != {"execute_code"}
            and (budget if budget is not None else agent.iteration_budget).used == 0):
        raise ValueError("completed tool round has no consumed iteration")


def capture(agent: Any, state: Any) -> dict[str, Any]:
    """Freeze exact loop state without capturing process identities or secrets."""
    loop = _selected(state, LOOP_FIELDS)
    saved = _selected(agent, AGENT_FIELDS)
    # This meter cell is lazy when metering is disabled; never inherit it from
    # a replacement that happened to execute another turn first.
    saved.setdefault("_turn_meter_cost_complete", True)
    validate_loop(loop)
    validate_agent(saved, loop)
    validate_guard(_selected(agent._tool_guardrails, GUARD_FIELDS))
    _check_boundary(agent, state)
    compressor = _selected(agent.context_compressor, COMPRESSOR_FIELDS)
    if set(compressor) != set(COMPRESSOR_FIELDS):
        raise ValueError("incomplete compressor state")
    _credential_free_route(decoded_view(compressor, {}))
    # Shared historical dictionaries must stay shared after decoding.
    indices = {id(row): i for i, row in enumerate(state.messages)}
    history = []
    for row in state.conversation_history or []:
        history.append(["ref", indices[id(row)]] if id(row) in indices else ["row", encode(row)])
    result = {
        "version": 2, "phase": "next_iteration", "session_id": agent.session_id,
        "route": encode(_route(agent)),
        "loop": encode(loop), "agent": encode(saved),
        "history": history, "budget": agent.iteration_budget.snapshot(),
        "guard": encode(_selected(agent._tool_guardrails, GUARD_FIELDS)),
        "todo": capture_todo(agent),
        "compressor": encode(compressor),
        "meter_elapsed": max(0.0, time.monotonic() - getattr(agent, "_turn_meter_started_at", time.monotonic())),
    }
    if len(json.dumps(result, allow_nan=False).encode()) > 4 * 1024 * 1024:
        raise ValueError("checkpoint exceeds 4 MiB")
    return result


def restore(agent: Any, payload: dict[str, Any], state_type: type) -> Any:
    """Validate before mutation; caller separately owns the original dispatch.

    Credentials/clients are supplied locally. A changed active route refuses
    instead of accidentally switching a fallback back to its primary route.
    """
    if (not isinstance(payload, dict) or set(payload) != _KEYS or type(payload["version"]) is not int or payload["version"] != 2
            or payload["phase"] != "next_iteration" or payload["session_id"] != agent.session_id):
        raise ValueError("incompatible checkpoint")
    if len(json.dumps(payload, allow_nan=False).encode()) > 4 * 1024 * 1024:
        raise ValueError("checkpoint exceeds 4 MiB")
    route, saved = decode(payload["route"]), decode(payload["agent"])
    loop, guard = decode(payload["loop"]), decode(payload["guard"])
    compressor = decode(payload["compressor"])
    if any(type(value) is not dict for value in (route, saved, loop, guard, compressor)):
        raise ValueError("invalid checkpoint records")
    if (route != _route(agent) or set(saved) - set(AGENT_FIELDS)
            or set(loop) != set(LOOP_FIELDS) or set(guard) != set(GUARD_FIELDS)
            or set(compressor) != set(COMPRESSOR_FIELDS)):
        raise ValueError("incompatible runtime state")
    budget = IterationBudget.from_snapshot(payload["budget"])
    todo = restore_todo(payload["todo"])
    elapsed = payload["meter_elapsed"]
    if type(elapsed) not in (int, float) or not 0 <= elapsed < float("inf"):
        raise ValueError("invalid meter clock")
    validate_loop(loop)
    names = validate_agent(saved, loop)
    if budget.max_total != saved["max_iterations"]:
        raise ValueError("inconsistent saved iteration budget")
    if not names <= set(agent.valid_tool_names):
        raise ValueError("saved tool implementation unavailable")
    messages = loop["messages"]
    history = []
    if type(payload["history"]) is not list:
        raise ValueError("invalid history")
    for entry in payload["history"]:
        if type(entry) is not list or len(entry) != 2:
            raise ValueError("invalid history entry")
        tag, item = entry
        if tag == "ref" and type(item) is int and 0 <= item < loop["current_turn_user_idx"]:
            history.append(messages[item])
        elif tag == "row":
            row = decode(item)
            if type(row) is not dict:
                raise ValueError("invalid history row")
            validate_message(row)
            history.append(row)
        else:
            raise ValueError("invalid history reference")
    state = state_type(**{name: loop[name] for name in LOOP_FIELDS}, conversation_history=history, moa_config=None)
    view = decoded_view(route, saved)
    view.iteration_budget = budget
    _check_boundary(view, state)
    _credential_free_route(decoded_view(compressor, {}))
    # Local unfinished work also prevents replacement installation.
    _check_boundary(agent, state, budget=budget)
    controller = ToolCallGuardrailController()
    validate_guard(guard)
    for name, value in guard.items():
        setattr(controller, name, value)
    install = {**saved, "iteration_budget": budget, "_tool_guardrails": controller,
               "valid_tool_names": names, "_pending_turn_meter": None,
               "_turn_meter_started_at": time.monotonic() - elapsed, "_session_messages": messages,
               "_flushed_db_message_ids": set(), "_db_flush_scan_prefix": None, "_last_flushed_db_idx": 0}
    if todo is not None:
        install["_todo_store"] = todo
    elif getattr(agent, "_todo_store", None) is not None:
        raise ValueError("incompatible todo runtime")
    # Resolve both plain cell maps before touching either; no fallible setters run.
    agent_cells = destination_storage(agent, set(install))
    compressor_cells, compressor_values = compressor_install(agent.context_compressor, compressor)
    compressor_cells.update(compressor_values)
    agent_cells.update(install)
    return state
