"""Admission before stop-gate interims, and after transforms on every terminal path.

A callback snapshot belongs to a single turn, including after plugin reload. A hold
never becomes a budget fallback. Retries use the ordinary loop's iteration, spend,
worker and authority checks; admission cannot extend or override any of them.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from agent.message_metadata import append_message

HOOK = "pre_final_gate"
FLAG = "_final_admission_synthetic"
WITHHELD = "This reply was withheld because final-answer admission did not succeed. No action or approval is requested."
HELD_NOTICE = ("[runtime] Your draft above was NOT shown to the user. Your next reply replaces it: "
               "include its full content; don't refer to it as 'above'.")
MAX_HOLDS = 2
logger = logging.getLogger(__name__)


@dataclass
class Admission:
    """Frozen callback custody; mutable counters are local to the owning agent turn."""

    manager: Any
    callbacks: tuple[Callable, ...]
    attempts: int = 0
    approved: str | None = None
    replaced: bool = False
    turn_rows: list[dict] = field(default_factory=list)


def _eligible(agent: Any, cb: Callable, background: bool) -> bool:
    fork = bool(getattr(agent, "_turn_origin", None) or getattr(agent, "_persist_disabled", False))
    return ((not background or getattr(cb, "include_background", False) is True)
            and (not fork or getattr(cb, "include_forks", False) is True))


def begin_turn(agent: Any) -> None:
    """Freeze eligible gates before inference; never read a different profile's manager."""
    from agent.delegation_context import owned_kanban_task
    from hermes_cli.plugins import get_plugin_manager

    manager = get_plugin_manager()
    background = ((getattr(agent, "platform", "") or "") == "cron"
                  or (getattr(agent, "_delegate_depth", 0) or 0) > 0
                  or bool(owned_kanban_task()))
    with manager._discovery_lock:
        callbacks = tuple(cb for cb in manager.iter_hook_callbacks(HOOK) if _eligible(agent, cb, background))
        agent._final_admission = Admission(manager, callbacks)
        # An unbuffered veto cannot retract a streamed draft. Sample under the reload lock.
        agent._hold_stream = bool(agent._hold_stream or callbacks)


def _turn_rows(messages: list[dict]) -> list[dict]:
    """The current human turn, excluding synthetic retry boundaries and observed notices."""
    from agent.conversation_compression import _is_real_user_message
    from session_rules.turns import is_ephemeral_scaffolding

    for index in range(len(messages) - 1, -1, -1):
        row = messages[index]
        if _is_real_user_message(row) and not is_ephemeral_scaffolding(row):
            return list(messages[index:])
    return list(messages)


def _decision(state: Admission, agent: Any, text: str, messages: list[dict], budget: int) -> tuple[str, str]:
    """Every gate sees the same candidate; rejection wins over appends or other gates."""

    payload = dict(session_id=getattr(agent, "session_id", "") or "",
                   platform=getattr(agent, "platform", "") or "", model=getattr(agent, "model", "") or "",
                   final_response=text, turn_messages=_turn_rows(messages), attempt=state.attempts,
                   hold_budget=budget, turn_id=getattr(agent, "_current_turn_id", "") or "",
                   interrupt_requested=bool(getattr(agent, "_interrupt_requested", False)))
    # Stop is a refusal, not a zero-budget validation request. In particular it
    # must not start auxiliary inference in a gate, even on replacement rechecks.
    if payload["interrupt_requested"]:
        return WITHHELD, ""
    try:
        results = []
        for callback in state.callbacks:
            results.extend(state.manager._run_hook_callbacks(HOOK, (callback,), payload))
            if getattr(agent, "_interrupt_requested", False):
                return WITHHELD, ""
    except (Exception, SystemExit):  # health: allow BLE001 -- admission dispatch failure must withhold the unvalidated draft
        logger.warning("Final-answer admission dispatch failed", exc_info=True)
        return WITHHELD, ""

    replacements, nudges = [], []
    for result in results:
        if not isinstance(result, dict):
            return WITHHELD, ""
        replacement = result.get("replace")
        if result.get("hold"):
            nudge = result.get("nudge")
            nudges.append(nudge.strip() if isinstance(nudge, str) and nudge.strip() else "Revise the withheld draft.")
        elif isinstance(replacement, str) and replacement.strip():
            replacements.append(replacement.strip())
        else:
            return WITHHELD, ""
    if nudges:
        return WITHHELD, "\n\n".join(nudges)
    if replacements:
        return (replacements[0] if len(set(replacements)) == 1 else WITHHELD), ""
    return text, ""


def evaluate_candidate(agent: Any, text: str, messages: list[dict], *, retry: bool = True) -> tuple[str, bool]:
    """Return admitted text and whether a private retry was appended. Fail closed at exhaustion."""
    state = getattr(agent, "_final_admission", None)
    if not isinstance(state, Admission) or not state.callbacks:
        return text, False
    if state.approved == text and not getattr(agent, "_interrupt_requested", False):
        return text, False
    state.turn_rows = list(messages)
    budget = MAX_HOLDS if retry and not getattr(agent, "_interrupt_requested", False) else 0
    admitted, nudge = _decision(state, agent, text, messages, budget)
    if nudge and state.attempts < budget:
        state.attempts += 1
        append_message(messages, {"role": "assistant", "content": text, "display_kind": "hidden", FLAG: True})
        append_message(messages, {"role": "user", "content": HELD_NOTICE + "\n\n" + nudge, FLAG: True})
        agent._session_messages = messages
        return WITHHELD, True

    if admitted != text and not nudge:
        # A replacement is a new candidate, not permission to bypass another gate.
        # Recheck at zero hold budget; conflicting/cyclic rewrites fail closed.
        for _ in range(2):
            checked, pending = _decision(state, agent, admitted, messages, 0)
            if pending:
                admitted = WITHHELD
                break
            if checked == admitted:
                break
            admitted = checked
        else:
            admitted = WITHHELD
    state.replaced = admitted != text
    state.approved = admitted
    return admitted, False


def end_turn(agent: Any, result: Any) -> None:
    """Discard private retries at the outer loop exit, including exceptions and early returns.

    Preserve list identity for live aliases. A result may own a different history list;
    the admission snapshot may also retain an earlier list after compaction.
    """
    histories = [getattr(agent, "_session_messages", None)]
    if isinstance(result, dict):
        histories.append(result.get("messages"))
    state = getattr(agent, "_final_admission", None)
    if isinstance(state, Admission):
        histories.append(state.turn_rows)
    for rows in histories:
        if isinstance(rows, list):
            rows[:] = [row for row in rows if not (isinstance(row, dict) and row.get(FLAG))]


def terminal_text(agent: Any, text: Any) -> Any:
    """No continuation is authorized here: summaries, interrupts and transformed output recheck at zero."""
    state = getattr(agent, "_final_admission", None)
    if not isinstance(text, str) or not isinstance(state, Admission) or not state.callbacks:
        return text
    messages = getattr(agent, "_session_messages", None) or state.turn_rows
    return evaluate_candidate(agent, text, messages, retry=False)[0]
