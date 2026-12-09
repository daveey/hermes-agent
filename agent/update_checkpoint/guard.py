"""Closed typed guardrail records: constructors alone do not validate annotations."""
from __future__ import annotations

from collections import deque
from dataclasses import fields
from types import UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController, ToolCallSignature, ToolGuardrailDecision

_RECORDS = {LoopCapConfig, ToolCallGuardrailConfig, ToolCallSignature, ToolGuardrailDecision}
_GUARD_TYPES = {
    "config": ToolCallGuardrailConfig,
    "_exact_failure_counts": dict[ToolCallSignature, int],
    "_same_tool_failure_sigs": dict[str, set[ToolCallSignature]],
    "_progress_since_failure": dict[ToolCallSignature, bool],
    "_no_progress": dict[ToolCallSignature, tuple[str, int]],
    "_successful_streak_sig": ToolCallSignature | None,
    "_successful_streak_result": str, "_successful_streak_count": int,
    "_halt_decision": ToolGuardrailDecision | None,
    "_identical_streak_sig": ToolCallSignature | None,
    "_identical_streak_result_hash": str, "_identical_streak_count": int,
    "_identical_streak_first_call_id": str,
    "_call_history": deque[tuple[ToolCallSignature, str, bool]],
    "_persisted_result_paths": dict[str, str],
    "_turn_web_search_count": int, "_turn_subagent_count": int,
}


def _matches(value: Any, hint: Any) -> bool:
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, UnionType):
        return any(_matches(value, part) for part in args)
    if origin is dict:
        return type(value) is dict and all(_matches(k, args[0]) and _matches(v, args[1]) for k, v in value.items())
    if origin is tuple:
        return type(value) is tuple and len(value) == len(args) and all(_matches(v, t) for v, t in zip(value, args))
    if origin in (set, frozenset, deque):
        return type(value) is origin and all(_matches(v, args[0]) for v in value)
    if hint in _RECORDS:
        if type(value) is not hint:
            return False
        types = get_type_hints(hint)
        return all(_matches(getattr(value, f.name), types[f.name]) for f in fields(hint))
    return type(value) is hint and (hint is not int or value >= 0)


def validate_guard(guard: dict[str, Any]) -> None:
    if guard.keys() != _GUARD_TYPES.keys() or any(not _matches(guard[key], hint) for key, hint in _GUARD_TYPES.items()):
        raise ValueError("invalid guardrail state")
    if guard["_call_history"].maxlen != ToolCallGuardrailController()._call_history.maxlen:
        raise ValueError("invalid guardrail history bound")
