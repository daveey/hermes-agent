"""Model-directed compression; live history is supplied only by the agent's inline executor."""

from __future__ import annotations

import json
from typing import Any

from agent.context_self_prune import ContextSelfPruner, PruneRange
from agent.model_metadata import estimate_messages_tokens_rough
from session_rules.turns import flatten_message_text
from tools.registry import registry, tool_error


CONTEXT_PRUNE_SCHEMA = {
    "name": "context_prune",
    "description": (
        "Inspect conversation message indices and estimated token weights, then prune stale ranges "
        "at subtask boundaries. Inspect again after an edit: indices are zero-based, end-exclusive "
        "and all ranges refer to the same pre-edit history. System/developer prompts, the initial "
        "task, the entire current user turn and partial tool-call/result groups are protected. "
        "An optional concise summary replaces a range; omit it to drop the range. Edits are "
        "transactional: a provider rejection restores the original history and retries once."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["inspect", "prune"]},
            "ranges": {
                "type": "array", "minItems": 1, "maxItems": 64,
                "items": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "integer", "minimum": 0},
                        "end": {"type": "integer", "minimum": 1},
                        "summary": {"type": "string", "maxLength": 1000},
                    },
                    "required": ["start", "end"], "additionalProperties": False,
                },
            },
        },
        "required": ["action"], "additionalProperties": False,
    },
}


def parse_ranges(ranges: Any) -> list[PruneRange]:
    """Validate direct callers too, before constructing the immutable edit plan."""
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 64:
        raise ValueError("prune requires between 1 and 64 ranges")
    result = []
    for item in ranges:
        if not isinstance(item, dict) or set(item) - {"start", "end", "summary"}:
            raise ValueError("Each range requires start, end and an optional summary")
        summary = item.get("summary")
        if summary is not None and (not isinstance(summary, str) or len(summary) > 1000):
            raise ValueError("summary must be a string of at most 1000 characters")
        result.append(PruneRange(item.get("start"), item.get("end"), summary))
    return result


def inspect_history(messages: list[dict[str, Any]], current_turn_start: int) -> dict[str, Any]:
    """Bounded previews, never raw tool arguments, image URLs or full result bodies."""
    names: dict[str, str] = {}
    rows = []
    first_user = next((i for i, m in enumerate(messages) if m.get("role") == "user"), -1)
    for idx, message in enumerate(messages):
        for call in message.get("tool_calls") or ():
            if isinstance(call, dict):
                names[call.get("id", "")] = (call.get("function") or {}).get("name", "")
        role = message.get("role", "")
        rows.append({
            "idx": idx, "role": role,
            "tool_name": message.get("name") or names.get(message.get("tool_call_id", ""), ""),
            "est_tokens": estimate_messages_tokens_rough([message]),
            "preview": " ".join(flatten_message_text(message.get("content")).split())[:80],
            "protected": role in ("system", "developer") or idx == first_user or idx >= current_turn_start,
        })
    return {"items": rows, "items_total": len(rows), "tokens_total_est": estimate_messages_tokens_rough(messages)}


def context_prune_tool(
    action: str, ranges: Any = None, *, messages: list[dict[str, Any]] | None = None,
    pruner: ContextSelfPruner | None = None, current_turn_start: int | None = None,
) -> str:
    """Standalone structured API; the runtime wraps prune to preserve logs and publish telemetry."""
    if messages is None or pruner is None or type(current_turn_start) is not int:
        return tool_error("context_prune requires a live agent conversation")
    if action == "inspect":
        return json.dumps(inspect_history(messages, current_turn_start), ensure_ascii=False)
    if action != "prune":
        return tool_error("action must be inspect or prune")
    try:
        plan = parse_ranges(ranges)
        before_items, before_tokens = len(messages), estimate_messages_tokens_rough(messages)
        pruner.prune(messages, plan, current_turn_start=current_turn_start)
    except ValueError as error:
        return tool_error(str(error))
    return json.dumps({
        "items_before": before_items, "items_after": len(messages),
        "tokens_before_est": before_tokens, "tokens_after_est": estimate_messages_tokens_rough(messages),
    })


def check_context_prune_requirements() -> bool:
    """Local conversation compression has no external dependencies."""
    return True


registry.register(
    name="context_prune", toolset="context_prune", schema=CONTEXT_PRUNE_SCHEMA,
    handler=lambda args, **kw: context_prune_tool(args.get("action"), args.get("ranges")),
    check_fn=check_context_prune_requirements, emoji="✂️",
)
