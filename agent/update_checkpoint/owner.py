"""Default-off owner of a single original request's durable post-tool handoff.

The daemon owns artifact replacement. This adapter only consumes CP's ordinary
60-second lease and dispatch CAS; a lost dispatch reply must never be retried as
execution. No scheduling, approval or process-retirement authority lives here.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from agent.update_checkpoint.cut import PauseRequest
from agent.update_checkpoint.state import restore
from agent.update_checkpoint.values import decode
from persistence.core.errors import AuthorityRefusal, Conflict, NotFound


def durable_tool_row_id(payload: dict[str, Any]) -> int:
    """Highest durable row id of the completed tool batch, from the post-flush stamps.

    CP independently re-derives the whole batch from its own rows; this id only
    selects it. An unstamped result means the flush did not make it durable.
    """
    messages = decode(payload["loop"])["messages"]
    last = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "assistant"), None)
    if last is None:
        raise ValueError("completed tool batch required")
    ids = [row.get("_row_id") for row in messages[last + 1:]]
    if not ids or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("tool results are not durable")
    return max(ids)


class CheckpointOwner:
    """Explicitly installed owner; transport is the existing authenticated CP client.

    Construct with the canonical admission payload, not a reconstructed user
    message. A raw transcript reader must return the actual original request and
    completed round from durable storage, not the agent's in-memory list.
    """

    def __init__(self, transport: Any, identity: dict[str, Any], original_request: dict[str, Any], read_original: Any = None):
        self.transport = transport
        self.identity = deepcopy(identity)
        self.original_request = deepcopy(original_request)
        # Default derives the id from the flushed tool rows; the request itself is
        # the admission payload this owner was constructed with.
        self.read_original = read_original or (lambda payload: (self.original_request, durable_tool_row_id(payload)))
        self.request: PauseRequest | None = None

    def _call(self, operation: str, **extra: Any) -> dict[str, Any]:
        return self.transport.request("POST", f"/v1/runtime/update-steps/{operation}", body={**self.identity, **extra})

    def arm(self, agent: Any, *, update_id: str, task_id: str, enabled: bool = False) -> bool:
        """Called while the original request is active; never creates an input."""
        if enabled is not True or getattr(agent, "_update_checkpoint_enabled", False) is not True:
            return False
        if agent.session_id != self.identity["session_id"]:
            raise ValueError("checkpoint session mismatch")
        request = PauseRequest(update_id, task_id)
        acquired = self._call("acquire")
        if acquired.get("acquired") is not True or acquired["checkpoint"]["phase"] != "requested":
            return False
        if acquired["checkpoint"]["original_request"] != self.original_request:
            raise ValueError("checkpoint original request mismatch")
        self.request = request
        agent._update_checkpoint_owner = self
        agent._update_pause_request = request
        return True

    def refresh(self) -> bool:
        """Renew the ordinary 60s lease while the original step is still running."""
        return self._call("refresh").get("refreshed") is True

    def publish(self, agent: Any, request: PauseRequest, payload: dict[str, Any]) -> bool:
        """Called before unwinding the admitted turn, after its full flush."""
        if request is not self.request:
            raise ValueError("foreign checkpoint request")
        try:
            original, tool_id = self.read_original(payload)
            if original != self.original_request:
                raise ValueError("durable original request mismatch")
        except Exception:  # health: allow BLE001 -- read_original is caller-supplied; any failure refuses the optional cut
            # Nothing was sent to CP: the original loop keeps control (UPDATE is optional).
            agent._update_pause_request = None
            return False
        try:
            published = self._call("publish", tool_message_id=tool_id, execution_state=payload)["checkpoint"]
        except (AuthorityRefusal, Conflict, NotFound):
            # A definite CP refusal (409/4xx) committed nothing: the original
            # loop keeps control. Timeouts/5xx stay unknown and propagate.
            return False
        if published["phase"] == "aborted":
            agent._update_pause_request = None
            return False
        # An independent read, not the publication ACK, is the handoff artifact.
        durable = self._call("read")["checkpoint"]
        self._validate(durable, payload)
        return True

    def _validate(self, row: dict[str, Any], payload: dict[str, Any]) -> None:
        if (row["session_id"] != self.identity["session_id"]
                or row["admission_id"] != self.identity["admission_id"]
                or row["generation"] != self.identity["generation"]
                or row["owner_epoch"] != self.identity["epoch"]
                or row["original_request"] != self.original_request
                or row["execution_state"] != payload):
            raise ValueError("durable checkpoint mismatch")
        loop = decode(payload["loop"])
        messages = loop["messages"]
        assistant = next(i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "assistant")
        batch = row["canonical_tool_batch"]
        if not isinstance(batch, dict):
            raise ValueError("durable complete tool batch required")
        expected = messages[assistant]
        if (batch["assistant"]["tool_calls"] != expected["tool_calls"]
                or batch["assistant"]["content"] != expected.get("content", "")):
            raise ValueError("durable assistant mismatch")
        local = {m["tool_call_id"]: m for m in messages[assistant + 1:]}
        results = batch["results"]
        if len(results) != len(local) or {r["tool_call_id"] for r in results} != set(local):
            raise ValueError("durable result batch mismatch")
        for result in results:
            if result["content"] != local[result["tool_call_id"]]["content"]:
                raise ValueError("durable tool result mismatch")

    def resume(self, agent: Any, *, dispatch_id: str, enabled: bool = False) -> dict[str, Any] | None:
        """Continue the same loop once; duplicate dispatch is deliberately silent.

        The caller must bind the owning runtime/accounting scopes and retire the
        predecessor before invoking. This is not a new run_conversation turn.
        """
        if enabled is not True or getattr(agent, "_update_checkpoint_enabled", False) is not True:
            return None
        row = self._call("read")["checkpoint"]
        if row["phase"] != "paused":
            return None
        payload = row["execution_state"]
        self._validate(row, payload)
        from agent.conversation_loop import _LoopState
        from agent.turn_loop.driver import drive_turn_loop
        state = restore(agent, payload, _LoopState)
        # Validation/restore happens before consuming the one-shot grant.
        grant = self._call("claim-dispatch", dispatch_id=dispatch_id)
        if grant.get("claimed") is not True:
            return None
        self._validate(grant["checkpoint"], payload)
        agent._update_pause_request = None
        return drive_turn_loop(agent, state)
