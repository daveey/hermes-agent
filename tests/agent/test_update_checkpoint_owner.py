"""Owner protocol tests; controlled CP transport, not native acceptance."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from agent.update_checkpoint.owner import CheckpointOwner
from agent.update_checkpoint.state import capture
from tests.agent.test_update_checkpoint_state import fixture


class Transport:
    def __init__(self, agent, state):
        self.calls = []
        self.row = {"session_id": agent.session_id, "admission_id": "admission", "generation": 1,
                    "owner_epoch": 1, "original_request": {"text": "original request"}, "phase": "requested"}
        self.batch = {"assistant": deepcopy(state.messages[-2]), "results": [deepcopy(state.messages[-1])]}

    def request(self, method, path, *, body):
        op = path.rsplit("/", 1)[-1]
        self.calls.append(op)
        if op == "acquire":
            return {"acquired": True, "checkpoint": deepcopy(self.row)}
        if op == "publish":
            self.row.update(phase="paused", execution_state=deepcopy(body["execution_state"]),
                            canonical_tool_batch=deepcopy(self.batch))
        if op == "claim-dispatch":
            claimed = self.row["phase"] == "paused"
            self.row["phase"] = "dispatching"
            return {"claimed": claimed, "checkpoint": deepcopy(self.row)}
        return {"checkpoint": deepcopy(self.row)}


def setup_owner():
    agent, state = fixture()
    agent._update_checkpoint_enabled = True
    transport = Transport(agent, state)
    owner = CheckpointOwner(transport, {"session_id": agent.session_id, "admission_id": "admission",
                            "holder": "controller", "epoch": 1, "generation": 1},
                            {"text": "original request"}, lambda payload: ({"text": "original request"}, 5))
    return owner, transport, agent, state


def test_owner_publishes_reads_back_then_dispatches_same_request_once():
    owner, transport, agent, state = setup_owner()
    assert owner.arm(agent, update_id="update", task_id="task", enabled=True)
    payload = capture(agent, state)
    assert owner.request is not None
    assert owner.publish(agent, owner.request, payload)
    assert transport.calls == ["acquire", "publish", "read"]
    replacement, _ = fixture()
    replacement._update_checkpoint_enabled = True
    with patch("agent.turn_loop.driver.drive_turn_loop", return_value={"final_response": "finished"}) as drive:
        assert owner.resume(replacement, dispatch_id="once", enabled=True) == {"final_response": "finished"}
        assert drive.call_args.args[1].effective_task_id == "task"
        assert drive.call_args.args[1].messages[-1]["content"] == "original result"
        assert owner.resume(replacement, dispatch_id="once", enabled=True) is None
        assert owner.resume(replacement, dispatch_id="different", enabled=True) is None
        assert drive.call_count == 1
    assert transport.calls.count("claim-dispatch") == 1


@pytest.mark.parametrize("mutation", ["result", "assistant", "request", "generation", "batch"])
def test_owner_rejects_incompatible_durable_readback_before_dispatch(mutation):
    owner, transport, agent, state = setup_owner()
    assert owner.arm(agent, update_id="update", task_id="task", enabled=True)
    assert owner.request is not None
    assert owner.publish(agent, owner.request, capture(agent, state))
    mutations = {
        "result": lambda: transport.row["canonical_tool_batch"]["results"][0].update(content="different"),
        "assistant": lambda: transport.row["canonical_tool_batch"]["assistant"].update(tool_calls=[]),
        "request": lambda: transport.row.update(original_request={"text": "new input"}),
        "generation": lambda: transport.row.update(generation=2),
        "batch": lambda: transport.row.update(canonical_tool_batch=None),
    }
    mutations[mutation]()
    with pytest.raises(ValueError):
        owner.resume(agent, dispatch_id="no", enabled=True)
    assert "claim-dispatch" not in transport.calls


def test_owner_is_default_off_and_does_not_create_admissions_or_answer_asks():
    owner, transport, agent, _ = setup_owner()
    assert owner.arm(agent, update_id="update", task_id="task") is False
    assert owner.resume(agent, dispatch_id="no") is None
    assert transport.calls == []
