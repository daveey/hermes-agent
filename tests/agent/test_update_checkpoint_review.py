"""Permanent regression cases from independent cold review of the disabled prefix."""
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from agent.conversation_loop import _LoopState
from agent.update_checkpoint.cut import PauseRequest, checkpoint_after_tool
from agent.update_checkpoint.state import capture, restore
from agent.update_checkpoint.values import decode, encode
from tests.agent.test_update_checkpoint_state import fixture
from tests.agent import test_update_checkpoint_driver as driver_tests

isolated_turns = driver_tests.isolated_turns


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


@pytest.mark.parametrize("error", [RuntimeError("storage"), OSError("storage"), ValueError("storage"), sqlite3.OperationalError("storage")])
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


@pytest.mark.parametrize("overrides", [{"messages": 42}, {"messages": []}, {"tools": []},
                                       {"extra_body": {"messages": []}}, {"model": "other-model"}])
def test_request_overrides_are_outside_checkpoint_scope(overrides):
    source, state = fixture()
    target, _ = fixture()
    before = vars(target).copy()
    payload = capture(source, state)
    saved = decode(payload["agent"])
    saved["request_overrides"] = overrides
    payload["agent"] = encode(saved)
    with pytest.raises(ValueError, match="request_overrides"):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is item for key, item in before.items())
    source.request_overrides = overrides
    with pytest.raises(ValueError, match="request_overrides"):
        capture(source, state)


def test_storage_error_at_last_iteration_does_not_end_original_turn():
    from agent.iteration_budget import IterationBudget
    from tests.agent import test_update_checkpoint_driver as driver_tests
    from types import SimpleNamespace

    agent = driver_tests.make_agent()
    agent.max_iterations = 2
    agent.iteration_budget = IterationBudget(2)
    agent._update_checkpoint_enabled = True
    agent._update_pause_request = PauseRequest("update", "original-request")
    call = SimpleNamespace(id="original-tool", type="function",
                           function=SimpleNamespace(name="read_file", arguments='{"path":"one"}'))
    agent.client.chat.completions.create.side_effect = [driver_tests.response("", [call]), driver_tests.response("Finished.")]
    # Ordinary persistence remains successful; only the additional optional cut
    # fails. The trace distinguishes it from finalization's own flush.
    from agent.update_checkpoint.cut import checkpoint_after_tool as cut
    original_flush = agent._flush_messages_to_session_db

    def failing_cut(current, state):
        current._flush_messages_to_session_db = MagicMock(side_effect=sqlite3.OperationalError("locked"))
        try:
            return cut(current, state)
        finally:
            current._flush_messages_to_session_db = original_flush

    with patch("agent.update_checkpoint.cut.checkpoint_after_tool", side_effect=failing_cut), \
            patch("tools.calls.handle_function_call", return_value="one completed result") as tool:
        result = agent.run_conversation("Read one then finish.", task_id="original-request")
    assert result["final_response"] == "Finished."
    assert agent.client.chat.completions.create.call_count == 2
    assert tool.call_count == 1


def test_missing_compressor_record_refuses_without_installation():
    source, state = fixture()
    target, _ = fixture()
    payload = capture(source, state)
    payload["compressor"] = encode({})
    before = vars(target).copy()
    compressor_before = vars(target.context_compressor).copy()
    with pytest.raises(ValueError):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is value for key, value in before.items())
    assert vars(target.context_compressor) == compressor_before


def test_changed_provider_routing_refuses_without_installation():
    source, state = fixture()
    target, _ = fixture()
    source.providers_allowed = ["Anthropic"]
    target.providers_allowed = []
    payload = capture(source, state)
    before = vars(target).copy()
    with pytest.raises(ValueError):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is value for key, value in before.items())


def test_changed_prefill_refuses_before_installation():
    source, state = fixture()
    target, _ = fixture()
    source.prefill_messages = [{"role": "assistant", "content": "frozen prefill"}]
    target.prefill_messages = []
    payload = capture(source, state)
    before = vars(target).copy()
    with pytest.raises(ValueError):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is value for key, value in before.items())


@pytest.mark.parametrize("sidecar", [42, {}, True])
def test_malformed_api_content_refuses_before_installation(sidecar):
    source, state = fixture()
    target, _ = fixture()
    payload = capture(source, state)
    record = decode(payload["loop"])
    record["messages"][record["current_turn_user_idx"]]["api_content"] = sidecar
    payload["loop"] = encode(record)
    before = vars(target).copy()
    with pytest.raises(ValueError, match="api content"):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is value for key, value in before.items())
