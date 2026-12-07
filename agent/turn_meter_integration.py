"""Resource notes on fresh turn tails, before append-only persistence.

Never edit a row already sent to a provider or stored. The normal flush boundary
also runs for memory-only agents, so notes have identical replay semantics there.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, replace
from typing import Any

from agent.context_compressor import _DB_PERSISTED_MARKER
from agent.turn_meter import TurnMeterSnapshot, format_turn_meter


@dataclass(frozen=True)
class PendingTurnMeter:
    first_new_row: int
    snapshot: TurnMeterSnapshot


def turn_meter_enabled(section: dict[str, Any]) -> bool:
    """Resolve the explicit 0/1 override; malformed overrides leave config alone."""
    override = os.environ.get("HERMES_TURN_METER")  # health: allow HX002 -- approved resource-meter spec requires an explicit 0/1 process override
    if override in ("0", "1"):
        return override == "1"
    return section.get("turn_meter", True) is not False


def begin_turn_meter(agent: Any) -> None:
    """Reset only run-local note state; cumulative cost completeness stays sticky."""
    agent._pending_turn_meter = None
    agent._turn_meter_request_id = None
    agent._turn_meter_started_at = time.monotonic()


def stage_turn_meter(
    agent: Any, messages: list[dict], turn: int, *,
    response: Any = None, usage: dict | None = None, context_tokens: int = 0,
) -> None:
    """Arm one note after a successful response, never during API retries."""
    if not getattr(agent, "_turn_meter_enabled", False):
        return
    request_id = agent._current_api_request_id
    if request_id == getattr(agent, "_turn_meter_request_id", None):
        return
    agent._turn_meter_request_id = request_id
    if usage is None:
        usage = getattr(agent, "_last_turn_usage", None) or {}
    if response is not None and not getattr(response, "usage", None):
        usage = {}
    # A later priced response cannot make an earlier unpriced call free. Keep
    # cumulative spend unknown once its accounting is incomplete in this agent.
    cost_known = bool(usage) and getattr(agent, "session_cost_status", "unknown") in (
        "estimated", "actual", "included",
    )
    agent._turn_meter_cost_complete = getattr(agent, "_turn_meter_cost_complete", True) and cost_known
    snapshot = TurnMeterSnapshot(
        turn=turn,
        context_tokens=usage.get("total_tokens", context_tokens),
        context_window=agent.context_compressor.context_length,
        input_tokens=usage.get("prompt_tokens", 0),
        cached_tokens=usage.get("cache_read_tokens", 0),
        cost_usd=agent.session_estimated_cost_usd if agent._turn_meter_cost_complete else None,
        max_iterations=agent.max_iterations,
        max_cost_usd=getattr(agent, "max_cost_usd", None),
    )
    agent._pending_turn_meter = PendingTurnMeter(len(messages), snapshot)


def attach_pending_turn_meter(agent: Any, messages: list[dict]) -> None:
    """Attach once to a NEW tool result or assistant row before its first flush.

    Assistant replay uses the existing api_content sidecar so the delivered answer
    is unchanged. Tool results carry ordinary text (including multimodal tails).
    The pending note survives the pre-execution flush of assistant(tool_calls).
    """
    pending = getattr(agent, "_pending_turn_meter", None)
    if pending is None or len(messages) <= pending.first_new_row:
        return
    # A continuation may already have appended its fresh user nudge. Only look
    # inside this response's new rows, never back through the cached prefix.
    tail = next((row for row in reversed(messages[pending.first_new_row:])
                 if row.get("role") in ("assistant", "tool") and not row.get("tool_calls")), None)
    if tail is None or tail.get(_DB_PERSISTED_MARKER):
        return
    line = format_turn_meter(replace(
        pending.snapshot, elapsed_s=time.monotonic() - agent._turn_meter_started_at,
    ))
    key = "api_content" if tail["role"] == "assistant" else "content"
    content = tail.get(key, tail.get("content"))
    if isinstance(content, list):
        tail[key] = [*content, {"type": "text", "text": line}]
    else:
        tail[key] = (content or "") + "\n\n" + line
    agent._pending_turn_meter = None
