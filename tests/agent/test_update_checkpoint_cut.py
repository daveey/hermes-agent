"""Real active-tool cut + controlled persistence, not Fleet/PG acceptance."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import conversation_loop as loop
from agent.relay_runtime import SESSION_COORDINATOR
from agent.update_checkpoint.cut import PauseRequest, PostToolCheckpointReady, checkpoint_after_tool
from agent.update_checkpoint.values import decode
from tests.agent import test_update_checkpoint_driver as driver_tests
from tests.agent.test_update_checkpoint_state import fixture

isolated_turns = driver_tests.isolated_turns


@pytest.mark.parametrize("flush_result", [None, False, 1, {}, "true"])
def test_cut_needs_explicit_successful_flush(flush_result):
    agent, state = fixture()
    agent._update_checkpoint_enabled = True
    agent._update_pause_request = PauseRequest("update", "task")
    agent._flush_messages_to_session_db = MagicMock(return_value=flush_result)
    checkpoint_after_tool(agent, state)
    agent._flush_messages_to_session_db.assert_called_once_with(state.messages, state.conversation_history)


@pytest.mark.parametrize("change", ["disabled", "foreign_task", "unsupported", "human_input", "opt_out", "replaced_request"])
def test_cut_refuses_ineligible_or_changed_request(change):
    agent, state = fixture()
    agent._update_checkpoint_enabled = True
    agent._update_pause_request = PauseRequest("update", "task")
    if change == "disabled":
        agent._update_checkpoint_enabled = False
    if change == "foreign_task":
        agent._update_pause_request = PauseRequest("update", "another-task")
    if change == "unsupported":
        agent.compression_enabled = True

    def flush(*args):
        if change == "human_input":
            agent._turn_user_intervened = True
        if change == "opt_out":
            agent._update_checkpoint_enabled = False
        if change == "replaced_request":
            agent._update_pause_request = PauseRequest("new-update", "task")
        return True

    agent._flush_messages_to_session_db = MagicMock(side_effect=flush)
    checkpoint_after_tool(agent, state)
    assert agent._flush_messages_to_session_db.call_count == (0 if change in {"disabled", "foreign_task", "unsupported"} else 1)


def test_real_tool_batch_unwinds_without_terminal_turn_or_facade_settlement(monkeypatch):
    agent = driver_tests.make_agent()
    agent.max_iterations = 2
    from agent.iteration_budget import IterationBudget
    agent.iteration_budget = IterationBudget(2)
    calls = [SimpleNamespace(id=f"original-tool-{i}", type="function", function=SimpleNamespace(name="read_file", arguments=f'{{"path":"{i}"}}')) for i in range(2)]
    agent.client.chat.completions.create.return_value = driver_tests.response("", calls)
    agent._update_checkpoint_enabled = True
    effects, flushes = [], []

    def tool(*args, **kwargs):
        effects.append("read")
        # Actual request arrives while the original tool step is active.
        agent._update_pause_request = PauseRequest("update", "original-request")
        return f"completed result {args[1]['path']}"

    def flush(messages, history=None):
        flushes.append([row.copy() for row in messages])
        return True

    agent._flush_messages_to_session_db = MagicMock(side_effect=flush)
    finish_calls = MagicMock()
    end_turn = MagicMock()
    release = MagicMock()
    monkeypatch.setattr(SESSION_COORDINATOR, "finish_logical_calls", finish_calls)
    monkeypatch.setattr(SESSION_COORDINATOR, "end_turn", end_turn)
    monkeypatch.setattr(SESSION_COORDINATOR, "release_conversation", release)
    monkeypatch.setattr(loop, "_close_durable_failed_turn", MagicMock(side_effect=AssertionError("not a failed turn")))
    finalize = loop._finalize_from_state
    monkeypatch.setattr(loop, "_finalize_from_state", MagicMock(side_effect=AssertionError("not a terminal turn")))
    with patch("tools.calls.handle_function_call", side_effect=tool), pytest.raises(PostToolCheckpointReady) as ready:
        agent.run_conversation("Read both then finish.", task_id="original-request")
    payload = ready.value.payload
    saved = decode(payload["loop"])
    assert saved["effective_task_id"] == "original-request"
    assert [r["content"] for r in saved["messages"] if r["role"] == "user"] == ["Read both then finish."]
    assert [r["tool_call_id"] for r in saved["messages"] if r["role"] == "tool"] == ["original-tool-0", "original-tool-1"]
    assert len(effects) == 2
    assert agent.client.chat.completions.create.call_count == 1
    assert flushes[-1][-2:][0]["content"] == "completed result 0"
    assert flushes[-1][-1]["content"] == "completed result 1"
    finish_calls.assert_not_called()
    end_turn.assert_not_called()
    release.assert_not_called()
    loop._close_durable_failed_turn.assert_not_called()
    loop._finalize_from_state.assert_not_called()
    monkeypatch.setattr(loop, "_finalize_from_state", finalize)
    # Resume the same in-flight loop, never call the fresh-turn facade again.
    from agent.update_checkpoint.state import restore
    from agent.turn_loop.driver import drive_turn_loop
    replacement = driver_tests.make_agent()
    replacement.client.chat.completions.create.return_value = driver_tests.response("Both results received.")
    restored = restore(replacement, payload, loop._LoopState)
    with patch("tools.calls.handle_function_call", side_effect=AssertionError("completed tools cannot replay")):
        result = drive_turn_loop(replacement, restored)
    assert result["final_response"] == "Both results received."
    assert result["api_calls"] == 2
    assert replacement._current_turn_id == agent._current_turn_id
    assert replacement.client.chat.completions.create.call_count == 1
    assert len([r for r in result["messages"] if r["role"] == "user"]) == 1


@pytest.mark.parametrize("value", ["", 1, "bad\x00id", "x" * 513])
def test_pause_request_identity_is_bounded(value):
    with pytest.raises(ValueError):
        PauseRequest(value, "task")
