"""Cache-safe runtime budget status footer appended to tool results.

When ``agent.run_budget_seconds`` (from constructor, ``agent.run_budget_seconds`` config,
or ``HERMES_RUN_BUDGET_SECONDS``) is active, appends a compact footer such as::

    [budget: elapsed 4m12s / 20m | iter 14/500 | run 2/8]

to the newest unpersisted ``role: "tool"`` message. System prompts and already-persisted
rows are never mutated, preserving the prompt cache prefix.
"""
from __future__ import annotations

import math
import os
import sys
import time
from typing import Any, Mapping, Optional

_FOOTER_PREFIX = "[budget: "


def _parse_positive_int(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def resolve_run_budget_seconds(
    current: Optional[float],
    config_value: Any,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[float]:
    """Return the active run budget in seconds: explicit arg > config > HERMES_RUN_BUDGET_SECONDS."""
    from agent.agent_init import _normalize_run_budget_seconds

    if current is not None:
        return current
    from_cfg = _normalize_run_budget_seconds(config_value)
    if from_cfg is not None:
        return from_cfg
    src = os.environ if env is None else env
    raw_env = src.get("HERMES_RUN_BUDGET_SECONDS")  # health: allow HX002 -- worker daemon runtime wall-clock budget binding
    return _normalize_run_budget_seconds(raw_env)


def format_duration_compact(seconds: float) -> str:
    """Format a non-negative duration compactly (e.g. ``45s``, ``4m12s``, ``20m``, ``1h05m``)."""
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes}m" if rem == 0 else f"{minutes}m{rem:02d}s"
    hours, rem_s = divmod(total, 3600)
    minutes = rem_s // 60
    return f"{hours}h" if minutes == 0 else f"{hours}h{minutes:02d}m"


def format_budget_footer(
    agent: Any,
    *,
    now: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Build the compact budget status footer, or ``None`` when no run budget is active."""
    budget = getattr(agent, "run_budget_seconds", None)
    started = getattr(agent, "_run_budget_started_at", None)
    if not budget or not started:
        return None
    try:
        budget_s = float(budget)
        started_s = float(started)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(budget_s) and budget_s > 0 and math.isfinite(started_s)):
        return None

    elapsed_s = max(0.0, (time.time() if now is None else float(now)) - started_s)
    parts = [f"elapsed {format_duration_compact(elapsed_s)} / {format_duration_compact(budget_s)}"]

    ib = getattr(agent, "iteration_budget", None)
    if ib is not None:
        max_total = getattr(ib, "max_total", None)
        used = getattr(ib, "used", None)
        if (
            isinstance(max_total, int) and not isinstance(max_total, bool)
            and 0 < max_total < sys.maxsize
            and isinstance(used, int) and not isinstance(used, bool)
            and used >= 0
        ):
            parts.append(f"iter {used}/{max_total}")

    src = os.environ if env is None else env
    run_count = _parse_positive_int(
        src.get("HERMES_CARD_RUN_COUNT")  # health: allow HX002 -- Aurora worker daemon runtime card run counter
    )
    max_runs = _parse_positive_int(
        src.get("HERMES_CARD_MAX_RUNS")  # health: allow HX002 -- Aurora worker daemon runtime card max-runs cap
    )
    if run_count is not None and max_runs is not None:
        parts.append(f"run {run_count}/{max_runs}")

    return f"{_FOOTER_PREFIX}{' | '.join(parts)}]"


def _already_has_budget_footer(content: Any) -> bool:
    if isinstance(content, str):
        return content.startswith(_FOOTER_PREFIX) or f"\n\n{_FOOTER_PREFIX}" in content
    if isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and block["text"].startswith(_FOOTER_PREFIX)
            for block in content
        )
    return False


def append_run_budget_footer(
    agent: Any,
    messages: list[dict[str, Any]],
    *,
    now: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Append the runtime budget footer to the newest unpersisted ``role: "tool"`` message."""
    if getattr(agent, "_interrupt_requested", False):
        return False
    footer = format_budget_footer(agent, now=now, env=env)
    if not footer or not messages:
        return False

    from agent.context_compressor import _DB_PERSISTED_MARKER

    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            break
        if role != "tool":
            continue
        if msg.get(_DB_PERSISTED_MARKER):
            return False
        existing = msg.get("content", "")
        if _already_has_budget_footer(existing):
            return False
        if isinstance(existing, str):
            msg["content"] = f"{existing}\n\n{footer}" if existing else footer
            return True
        if isinstance(existing, list) or existing is None:
            msg["content"] = [*(existing or []), {"type": "text", "text": footer}]
            return True
        return False
    return False
