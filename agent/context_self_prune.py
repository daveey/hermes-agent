"""In-memory transactions for model-directed context compression.

Ranges are zero-based, end-exclusive, and refer to the same pre-edit history.
The caller supplies the current turn's first row and retains responsibility for
session logging/persistence. No transcript is written here. Slice 2's tool/loop
integration can use ``prune`` and ``call_provider`` without disabling automatic
ContextCompressor overflow protection.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any, Callable, TypeVar, cast


_Result = TypeVar("_Result")
History = list[dict[str, Any]]


@dataclass(frozen=True)
class PruneRange:
    """A half-open range in the original history, optionally replaced by a summary."""

    start: int
    end: int
    summary: str | None = None

    def __post_init__(self) -> None:
        if type(self.start) is not int or type(self.end) is not int:
            raise ValueError("Range indices must be integers")
        if self.start < 0 or self.end <= self.start:
            raise ValueError("Range must be nonempty with 0 <= start < end")
        if self.summary is not None and not isinstance(self.summary, str):
            raise ValueError("Range summary must be a string or None")


def _tool_groups(messages: History) -> list[range]:
    """Validate completed OpenAI-format tool rounds and return their atomic spans.

    Validate only the completed prefix, never the in-flight turn whose tool
    results may not have arrived yet. IDs are local to a round: older providers
    may reuse them in subsequent rounds.
    """
    groups = []
    pending: set[str] = set()
    start = 0
    for idx, message in enumerate(messages):
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise ValueError("Orphan or duplicate tool result in completed history")
            pending.remove(call_id)
            if not pending:
                groups.append(range(start, idx + 1))
            continue
        if pending:
            raise ValueError("Unpaired tool call in completed history")
        calls = message.get("tool_calls") or []
        if calls:
            if role != "assistant":
                raise ValueError("Tool calls must belong to an assistant message")
            ids = [call.get("id") if isinstance(call, dict) else getattr(call, "id", None) for call in calls]
            if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
                raise ValueError("Tool call IDs must be nonempty and unique within a round")
            pending = set(cast(list[str], ids))
            start = idx
    if pending:
        raise ValueError("Unpaired tool call at completed-history boundary")
    return groups


# Provider stream validators do not always attach an HTTP response. Require
# pairing-specific language instead of treating arbitrary parsing errors as edits.
_PAIR_TERM = r"(?:tool[_ -]?(?:call|result|output|use)|tool_call_id|call_id|function[_ -]?call)"
_PAIR_FAILURE = (
    r"(?:unpaired|orphan(?:ed)?|unmatched|missing|without|no matching|not found|no tool output found|"
    r"must (?:be followed|have)|did not have)"
)
_PAIR_REJECTION = re.compile(
    rf"{_PAIR_FAILURE}.{{0,160}}{_PAIR_TERM}|{_PAIR_TERM}.{{0,160}}{_PAIR_FAILURE}",
    re.IGNORECASE | re.DOTALL,
)


def is_history_rejection(error: Exception) -> bool:
    """400/422 edits or a pairing-specific stream validation error permit rollback."""
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status in (400, 422) or bool(_PAIR_REJECTION.search(str(error)))


class ContextSelfPruner:
    """Own one pending compression transaction per conversation (single turn owner).

    ``last_good`` returns a defensive deep copy; callers cannot mutate the
    rollback checkpoint. A second prune is refused until the provider accepts
    the first. Invalid edits leave both the history and transaction unchanged.
    While pending, the owner may append tool results/steering rows, but must
    defer other history rewrites (including automatic compaction) until resolved.
    """

    def __init__(self) -> None:
        self._last_good: History | None = None
        self._pending = False
        self._pending_length = 0

    @property
    def last_good(self) -> History | None:
        return deepcopy(self._last_good)

    @property
    def self_prune_pending(self) -> bool:
        return self._pending

    def prune(self, messages: History, ranges: list[PruneRange], *, current_turn_start: int) -> None:
        """Apply a validated batch in place, checkpointing immediately before edit.

        System/developer rows, the initial user task and the entire active turn
        are protected. Partial tool rounds are refused, not silently expanded.
        Empty batches are no-ops. Summaries inherit the first removed row's role
        (user/assistant only); no tool-call or persistence metadata is inherited.
        """
        if self._pending:
            raise ValueError("A self-prune transaction is already pending provider acceptance")
        if type(current_turn_start) is not int or not 0 <= current_turn_start < len(messages):
            raise ValueError("current_turn_start must identify the active turn")
        if messages[current_turn_start].get("role") != "user":
            raise ValueError("The active turn must start at its user message")
        ordered = sorted(ranges, key=lambda item: item.start)
        if not ordered:
            return
        first_user = next((i for i, m in enumerate(messages) if m.get("role") == "user"), -1)
        removed: set[int] = set()
        for item in ordered:
            if item.end > current_turn_start:
                raise ValueError("Cannot prune the current in-flight turn")
            indices = set(range(item.start, item.end))
            if removed & indices:
                raise ValueError("Prune ranges must not overlap")
            if first_user in indices or any(messages[i].get("role") in ("system", "developer") for i in indices):
                raise ValueError("Cannot prune the system prompt or initial task")
            if item.summary and messages[item.start].get("role") not in ("user", "assistant"):
                raise ValueError("A summary must replace a user or assistant range")
            removed.update(indices)
        for group in _tool_groups(messages[:current_turn_start]):
            selected = removed.intersection(group)
            if selected and len(selected) != len(group):
                raise ValueError("Prune boundary would orphan a tool-call/result pair")
            # Multiple summaries inside one round would split its replacement.
            if selected and any(group.start < r.start < group.stop and r.summary for r in ordered):
                raise ValueError("Cannot insert a summary inside a tool round")
        edited = []
        cursor = 0
        for item in ordered:
            edited.extend(messages[cursor:item.start])
            if item.summary:
                edited.append({"role": messages[item.start]["role"],
                               "content": f"[harness] Context pruned: {item.summary}"})
            cursor = item.end
        edited.extend(messages[cursor:])
        checkpoint = deepcopy(messages)
        # Prepare everything before publishing either side of the transaction.
        messages[:] = edited
        self._last_good = checkpoint
        self._pending_length = len(edited)
        self._pending = True

    def provider_succeeded(self, messages: History) -> None:
        """Promote only after the entire provider response/stream validates."""
        if self._pending:
            checkpoint = deepcopy(messages)
            self._last_good = checkpoint
            self._pending = False
            self._pending_length = 0

    def rollback(self, messages: History, error: Exception) -> bool:
        """Restore once on a rejected edit, appending a bounded explanatory note.

        No pending edit means no retry permission. The restored snapshot is
        copied so later response/tool appends cannot mutate the saved history.
        Preserve append-only additions after pruning: in particular the prune
        tool's own result and parallel siblings must not be lost or re-executed.
        """
        if not self._pending or self._last_good is None or not is_history_rejection(error):
            return False
        restored = deepcopy(self._last_good)
        restored.extend(deepcopy(messages[self._pending_length:]))
        detail = " ".join(str(error).split())[:240] or type(error).__name__
        note = f"[harness] Context prune rolled back after provider rejection: {detail}. Retrying once."
        # Ride the active user's content, not a synthetic mid-tool user row.
        # This row is guaranteed to exist because prune protects the active turn.
        user_idx = next(i for i in range(len(restored) - 1, -1, -1) if restored[i].get("role") == "user")
        content = restored[user_idx].get("content")
        if isinstance(content, list):
            restored[user_idx]["content"] = [*content, {"type": "text", "text": note}]
        else:
            restored[user_idx]["content"] = f"{content or ''}\n\n{note}"
        messages[:] = restored
        self._pending = False
        self._pending_length = 0
        return True

    def call_provider(self, messages: History, request: Callable[[History], _Result]) -> _Result:
        """Call with the live history, rolling back and retrying at most once.

        ``request`` must assemble its payload from its argument on EACH attempt
        and consume/validate the complete response (including streams) before
        returning. Returning a lazy iterator is not provider success. Do not
        append response rows or perform tool effects until this method returns.
        Unrelated failures propagate and leave the edit pending for a later call.
        """
        try:
            result = request(messages)
        except Exception as error:
            if not self.rollback(messages, error):
                raise
            result = request(messages)
        self.provider_succeeded(messages)
        return result
