"""Nonterminal post-tool cut for an explicitly prepared owner handoff.

This is NOT a checkpoint publication or a dispatch grant. An owner that installs
this private request must catch PostToolCheckpointReady outside the whole turn
facade, verify the canonical original request and FULL completed batch under its
Postgres admission lock, and publish before swapping. The opt-in managed-worker
adapter installs this request only for a daemon-prepared continuation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent.update_checkpoint.state import capture


@dataclass(frozen=True)
class PauseRequest:
    update_id: str
    task_id: str

    def __post_init__(self) -> None:
        if any(type(v) is not str or not v or len(v) > 512 or "\x00" in v for v in (self.update_id, self.task_id)):
            raise ValueError("invalid UPDATE pause request")


class PostToolCheckpointReady(BaseException):
    """Unwind without synthesizing a final answer or settling the admission.

    BaseException is intentional: the ordinary provider/tool error retry boundary
    must never catch this disposition and accidentally repeat an executed tool.
    Only a prepared owner may consume it; it confers no permission to swap.
    """

    def __init__(self, request: PauseRequest, payload: dict[str, Any]):
        super().__init__("UPDATE post-tool checkpoint ready for owner verification")
        self.request, self.payload = request, payload


def checkpoint_after_tool(agent: Any, state: Any) -> None:
    """Default-off, called only after a complete real tool phase and meter note.

    Unsupported runtime, intervening human input, or an unsuccessful/absent
    persistence flush refuses the cut and leaves the ordinary turn in control.
    The owner still has to compare the canonical readback before publication.
    """
    request = getattr(agent, "_update_pause_request", None)
    if type(request) is not PauseRequest or getattr(agent, "_update_checkpoint_enabled", False) is not True:
        return
    if request.task_id != state.effective_task_id:
        return
    if getattr(agent, "_update_human_pending", False) is True:
        return  # a pending human approval/clarification keeps the original loop
    try:
        capture(agent, state)  # Validate eligibility BEFORE any extra write.
    except ValueError:
        return
    try:
        flushed = agent._flush_messages_to_session_db(state.messages, state.conversation_history)
    except Exception:  # health: allow BLE001 -- storage backends raise heterogeneous errors; any flush failure refuses the optional cut
        # An optional checkpoint flush is not another provider attempt. Keep
        # the original loop's budget and completed tool batch unchanged.
        return
    if flushed is not True:
        return
    try:
        # Flush can set persisted markers, adopt a session, or observe recent
        # input. Freeze only the actual post-flush state, never the prior copy.
        payload = capture(agent, state)
    except ValueError:
        return
    if (getattr(agent, "_update_pause_request", None) is not request
            or getattr(agent, "_update_checkpoint_enabled", False) is not True):
        return
    owner = getattr(agent, "_update_checkpoint_owner", None)
    if owner is not None:
        try:
            if not owner.publish(agent, request, payload):
                return
        except BaseException as exc:  # health: allow BLE001 -- cancellation/interrupt after a possibly committed publication must keep the nonterminal disposition
            # A committed publication with a lost reply cannot fall back to the
            # original loop. Preserve the nonterminal disposition for recovery.
            raise PostToolCheckpointReady(request, payload) from exc
    raise PostToolCheckpointReady(request, payload)
