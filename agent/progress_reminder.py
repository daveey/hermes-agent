"""Bounded progress nudges carried by existing interactive model requests only."""

from collections.abc import Callable
import time
from typing import Any

from agent.delegation_context import owned_kanban_task
from agent.oneshot_footprint import agent_is_oneshot
from agent.session_source import is_attended


class ProgressReminder:
    """A re-arming silence budget; only visible assistant prose resets its cap."""

    def __init__(
        self, clock: Callable[[], float] = time.monotonic,
        silent_responses: int = 5, silent_seconds: float = 60.0, max_reminders: int = 3,
    ):
        self.clock = clock
        self.silent_responses = silent_responses
        self.silent_seconds = silent_seconds
        self.max_reminders = max_reminders
        self.reset()

    def reset(self) -> None:
        self.silent = 0
        self.sent = 0
        self.since = self.clock()

    def observe(self, text: str) -> None:
        if text.strip():
            self.reset()
        else:
            self.silent += 1

    def note(self) -> str | None:
        if self.silent == 0 or self.sent >= self.max_reminders:
            return None
        now = self.clock()
        if self.silent < self.silent_responses and now - self.since < self.silent_seconds:
            return None
        self.sent += 1
        self.silent = 0
        self.since = now
        return "[harness] Give the user a brief, concrete progress update before continuing tool work."


def enabled_for_agent(agent: Any, requested: bool | None) -> bool:
    """Freeze a caller's choice, but never nudge autonomous workers or child agents."""
    if (owned_kanban_task() or getattr(agent, "side_agent", False)
            or int(getattr(agent, "_delegate_depth", 0) or 0) > 0 or agent_is_oneshot(agent)):
        return False
    # Gateway one-shot admissions may be bound after construction.
    from gateway.session_finite import finite_turn_required

    if finite_turn_required() is True:
        return False
    return requested if requested is not None else is_attended(agent)


def begin_turn(agent: Any) -> None:
    """A new user message owns a new silence budget, including on a cached agent."""
    agent._progress_reminder_note = None
    agent.progress_reminders = enabled_for_agent(agent, getattr(agent, "_progress_reminders_requested", None))
    reminder = getattr(agent, "_progress_reminder", None)
    if agent.progress_reminders:
        if reminder is None:
            agent._progress_reminder = ProgressReminder()
        else:
            reminder.reset()
    else:
        agent._progress_reminder = None


def observe_response(agent: Any, content: str | None) -> None:
    """Tool results and separate reasoning carriers deliberately never enter this path."""
    agent._progress_reminder_note = None
    reminder = getattr(agent, "_progress_reminder", None)
    if reminder is not None:
        reminder.observe(agent._strip_think_blocks(content or ""))


def add_request_note(agent: Any, api_messages: list[dict[str, Any]]) -> str:
    """Decorate only a copied user/tool tail; retain the note through preflight rebuilds."""
    reminder = getattr(agent, "_progress_reminder", None)
    if reminder is None or not api_messages or api_messages[-1].get("role") not in {"user", "tool"}:
        return ""
    note = getattr(agent, "_progress_reminder_note", None)
    if note is None:
        note = reminder.note()
        agent._progress_reminder_note = note
    if note is None:
        return ""
    tail = api_messages[-1]
    suffix = "\n\n" + note
    content = tail.get("content")
    if isinstance(content, list):
        content = [*content, {"type": "text", "text": suffix}]
    else:
        content = (content or "") + suffix
    api_messages[-1] = {**tail, "content": content}
    return suffix
