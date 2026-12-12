"""Real run_conversation -> post-tool cut -> owner publish/readback -> same-request resume.

The CP is a faithful in-memory model of update_steps.py semantics (durable rows
come only from what the flush stamped); this is NOT PG17/daemon/two-artifact acceptance.
"""
import itertools
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.update_checkpoint.cut import PauseRequest, PostToolCheckpointReady
from agent.update_checkpoint.owner import CheckpointOwner, durable_tool_row_id
from persistence.core.errors import Conflict, StoreUnavailable
from tests.agent import test_update_checkpoint_driver as driver_tests

isolated_turns = driver_tests.isolated_turns
REQUEST = {"text": "Read both then finish."}


class FakeCP:
    """Durable rows + the checkpoint row; mirrors acquire/publish/read/claim-dispatch."""

    def __init__(self):
        self.rows, self.calls, self.phase, self.row = [], [], None, None
        self.fail_publish = None
        self.recent_input = False

    def request(self, method, path, *, body):
        op = path.rsplit("/", 1)[-1]
        self.calls.append(op)
        if op == "acquire":
            self.phase = self.phase or "requested"
            return {"acquired": True, "checkpoint": self._view()}
        if op == "publish":
            if self.fail_publish:
                raise self.fail_publish
            if self.recent_input:
                self.phase = "aborted"
                return {"checkpoint": self._view()}
            assistant = next(i for i in range(len(self.rows) - 1, -1, -1) if self.rows[i]["role"] == "assistant")
            results = self.rows[assistant + 1:]
            if body["tool_message_id"] not in {r["id"] for r in results}:
                raise Conflict("session", "tool_result_not_active_step")
            self.row = {"execution_state": deepcopy(body["execution_state"]),
                        "canonical_tool_batch": {"assistant": deepcopy(self.rows[assistant]), "results": deepcopy(results)}}
            self.phase = "paused"
            return {"checkpoint": self._view()}
        if op == "claim-dispatch":
            claimed = self.phase == "paused"
            self.phase = "dispatching" if claimed else self.phase
            return {"claimed": claimed, "checkpoint": self._view()}
        return {"checkpoint": self._view()}

    def _view(self):
        return {"session_id": "same-original-session", "admission_id": "admission", "generation": 1,
                "owner_epoch": 1, "original_request": REQUEST, "phase": self.phase, **(self.row or {})}

    def flush(self, messages, history=None):
        ids = itertools.count(1)
        self.rows = []
        for message in messages:
            message["_row_id"] = message.get("_row_id") or next(ids) + 100
            self.rows.append({"id": message["_row_id"], "role": message["role"], "content": message.get("content"),
                              "tool_call_id": message.get("tool_call_id"), "tool_calls": message.get("tool_calls")})
        return True


def original_with_owner(cp):
    agent = driver_tests.make_agent()
    agent._update_checkpoint_enabled = True
    agent._flush_messages_to_session_db = MagicMock(side_effect=cp.flush)
    owner = CheckpointOwner(cp, {"session_id": agent.session_id, "admission_id": "admission", "holder": "controller",
                                 "epoch": 1, "generation": 1}, REQUEST)
    # CP's stored rows hold assistant calls as `tool_calls`/`content` for the batch comparison.
    orig_request = cp.request

    def request(method, path, *, body):
        out = orig_request(method, path, body=body)
        batch = (out.get("checkpoint") or {}).get("canonical_tool_batch")
        if batch:
            batch["assistant"]["content"] = batch["assistant"]["content"] or ""
        return out
    cp.request = request
    call = SimpleNamespace(id="original-tool", type="function", function=SimpleNamespace(name="read_file", arguments="{}"))
    agent.client.chat.completions.create.return_value = driver_tests.response("", [call])
    assert owner.arm(agent, update_id="update", task_id="original-request", enabled=True)
    return agent, owner


def run_original(agent):
    effects = []
    with patch("tools.calls.handle_function_call", side_effect=lambda *a, **k: effects.append(1) or "completed result"):
        with pytest.raises(PostToolCheckpointReady):
            agent.run_conversation("Read both then finish.", task_id="original-request")
    return effects


def test_published_checkpoint_resumes_same_request_once_with_silent_repeat():
    cp = FakeCP()
    agent, owner = original_with_owner(cp)
    assert run_original(agent) == [1]
    assert cp.calls == ["acquire", "publish", "read"] and cp.phase == "paused"
    replacement = driver_tests.make_agent()
    replacement._update_checkpoint_enabled = True
    replacement.client.chat.completions.create.return_value = driver_tests.response("Finished.")
    with patch("tools.calls.handle_function_call", side_effect=AssertionError("tool must not replay")):
        result = owner.resume(replacement, dispatch_id="one", enabled=True)
        assert result["final_response"] == "Finished."
        assert [m["content"] for m in result["messages"] if m["role"] == "user"] == ["Read both then finish."]
        assert owner.resume(replacement, dispatch_id="one", enabled=True) is None
        assert owner.resume(replacement, dispatch_id="two", enabled=True) is None
    assert cp.calls.count("claim-dispatch") == 1
    assert replacement.client.chat.completions.create.call_count == 1


def test_recent_input_abort_keeps_original_loop_running():
    cp = FakeCP()
    agent, _owner = original_with_owner(cp)
    cp.recent_input = True
    agent.client.chat.completions.create.side_effect = [
        agent.client.chat.completions.create.return_value, driver_tests.response("Original finished.")]
    with patch("tools.calls.handle_function_call", return_value="completed result"):
        result = agent.run_conversation("Read both then finish.", task_id="original-request")
    assert result["final_response"] == "Original finished."
    assert cp.phase == "aborted" and agent._update_pause_request is None


def test_definite_cp_refusal_leaves_original_in_control_but_unknown_commit_unwinds():
    cp = FakeCP()
    agent, _owner = original_with_owner(cp)
    cp.fail_publish = Conflict("session", "update_lease_lost")
    agent.client.chat.completions.create.side_effect = [
        agent.client.chat.completions.create.return_value, driver_tests.response("Original finished.")]
    with patch("tools.calls.handle_function_call", return_value="completed result"):
        assert agent.run_conversation("Read both then finish.", task_id="original-request")["final_response"] == "Original finished."
    cp = FakeCP()
    agent, _owner = original_with_owner(cp)
    cp.fail_publish = StoreUnavailable("lost reply")
    run_original(agent)  # unknown outcome: preserved nonterminal disposition, no fallback
    assert cp.phase == "requested"  # nothing was published or dispatched


def test_unstamped_tool_result_is_not_durable():
    from tests.agent.test_update_checkpoint_state import fixture
    from agent.update_checkpoint.state import capture
    a, state = fixture()
    state.messages[-1].pop("_db_persisted", None)
    with pytest.raises(ValueError):
        durable_tool_row_id(capture(a, state))


def test_pending_human_approval_result_is_not_a_checkpoint_boundary():
    import json
    from agent.update_checkpoint.state import capture
    from tests.agent.test_update_checkpoint_state import fixture
    agent, state = fixture()
    state.messages[-1]["content"] = json.dumps({"output": "", "exit_code": -1, "error": "needs approval",
                                                "status": "pending_approval", "approval_pending": True})
    for decorated in (state.messages[-1]["content"], state.messages[-1]["content"] + "\n\n[subdirectory hint] x"):
        state.messages[-1]["content"] = decorated
        with pytest.raises(ValueError, match="approval"):
            capture(agent, state)


def test_cancellation_during_publication_keeps_nonterminal_disposition():
    cp = FakeCP()
    agent, _owner = original_with_owner(cp)
    cp.fail_publish = KeyboardInterrupt()
    assert run_original(agent) == [1]
    assert cp.phase == "requested"


def test_unresolved_approval_in_an_earlier_round_of_the_turn_refuses():
    import json
    from agent.update_checkpoint.state import capture
    from tests.agent.test_update_checkpoint_state import fixture
    agent, state = fixture()
    earlier = [{"role": "assistant", "content": "", "tool_calls": [{"id": "ask", "function": {"name": "terminal", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "ask", "content": json.dumps({"output": "", "exit_code": -1, "status": "pending_approval"})}]
    state.messages[3:3] = earlier
    with pytest.raises(ValueError, match="approval"):
        capture(agent, state)
