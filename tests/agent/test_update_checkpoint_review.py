"""Permanent regression cases from independent cold review of the disabled prefix."""
from unittest.mock import MagicMock

import pytest

from agent.conversation_loop import _LoopState
from agent.update_checkpoint.cut import PauseRequest, checkpoint_after_tool
from agent.update_checkpoint.state import capture, restore
from agent.update_checkpoint.values import decode, encode
from tests.agent.test_update_checkpoint_state import fixture


@pytest.mark.parametrize("bad", ["schema", "history_content", "history_current_ref", "role_type"])
def test_schema_and_history_refuse_before_install(bad):
    source, state = fixture()
    target, _ = fixture()
    before = vars(target).copy()
    payload = capture(source, state)
    if bad == "schema":
        saved = decode(payload["agent"])
        saved["tools"][0]["function"]["parameters"] = []
        payload["agent"] = encode(saved)
    elif bad == "history_content":
        payload["history"] = [["row", encode({"role": "tool", "tool_call_id": "old", "content": 42})]]
    elif bad == "history_current_ref":
        payload["history"] = [["ref", state.current_turn_user_idx]]
    else:
        record = decode(payload["loop"])
        record["messages"][0]["role"] = []
        payload["loop"] = encode(record)
    with pytest.raises(ValueError):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is item for key, item in before.items())


@pytest.mark.parametrize("error", [RuntimeError("storage"), OSError("storage"), ValueError("storage")])
def test_checkpoint_flush_exception_leaves_loop_and_budget_unchanged(error):
    agent, state = fixture()
    agent._update_checkpoint_enabled = True
    agent._update_pause_request = PauseRequest("update", "task")
    agent._flush_messages_to_session_db = MagicMock(side_effect=error)
    budget = agent.iteration_budget.snapshot()
    calls = state.api_call_count
    checkpoint_after_tool(agent, state)
    assert agent.iteration_budget.snapshot() == budget
    assert state.api_call_count == calls
