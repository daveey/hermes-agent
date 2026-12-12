"""Exercise the real generic turn driver across JSON checkpoint restoration.

Provider/tool adapters are controlled; this is not the PG17/daemon/two-artifact
acceptance. The injected stop occurs only after the actual completed tool phase.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from agent import conversation_loop as loop
from agent.update_checkpoint.state import capture, restore
from agent.turn_loop.driver import drive_turn_loop
from agent.relay_runtime import HOST_REGISTRY, NoopRelayRuntime


@pytest.fixture(autouse=True)
def isolated_turns(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    relay = NoopRelayRuntime(profile_key="checkpoint-test", reason="controlled offline test")
    monkeypatch.setattr(HOST_REGISTRY, "for_profile", lambda *args, **kwargs: relay)


class CapturedPostTool(BaseException):
    pass


def response(content, calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls" if calls else "stop",
                           message=SimpleNamespace(content=content, tool_calls=calls))], model="test/model", usage=None)


def make_agent():
    schemas = [{"type": "function", "function": {"name": "read_file", "description": "frozen original schema",
                "parameters": {"type": "object", "properties": {}}}}]
    with (patch("tools.schemas.get_tool_definitions", return_value=schemas),
          patch("tools.schemas.check_toolset_requirements", return_value={}),
          patch("agent.process_bootstrap.OpenAI")):
        agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1/", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, session_id="same-original-session")
    agent._cached_system_prompt = "Frozen system prompt."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    agent._turn_meter_enabled = False
    agent.valid_tool_names = {"read_file"}
    agent.client = MagicMock()
    agent._persist_session = MagicMock()
    agent._save_trajectory = MagicMock()
    agent._cleanup_task_resources = MagicMock()
    return agent


@pytest.mark.parametrize("meter_enabled", [False, True])
def test_real_driver_restores_original_turn_without_second_user_or_tool(monkeypatch, meter_enabled):
    original = make_agent()
    original._turn_meter_enabled = meter_enabled
    call = SimpleNamespace(id="original-tool", type="function", function=SimpleNamespace(name="read_file", arguments="{}"))
    original.client.chat.completions.create.return_value = response("", [call])
    payloads, effects = [], []
    actual_phase = loop._run_phase

    def after_phase(fn, agent, state, **extra):
        verdict = actual_phase(fn, agent, state, **extra)
        if fn is loop.run_tool_round and verdict.action == "continue":
            payloads.append(json.loads(json.dumps(capture(agent, state))))
            raise CapturedPostTool()
        return verdict

    monkeypatch.setattr(loop, "_run_phase", after_phase)
    with patch("tools.calls.handle_function_call", side_effect=lambda *args, **kwargs: effects.append("read") or "completed original result"):
        try:
            original.run_conversation("Read then finish.", task_id="original-request")
        except CapturedPostTool:
            pass
    assert len(payloads) == 1
    assert effects == ["read"]
    assert original.client.chat.completions.create.call_count == 1
    monkeypatch.setattr(loop, "_run_phase", actual_phase)
    replacement = make_agent()
    replacement.client.chat.completions.create.return_value = response("Finished from the completed result.")
    saved = restore(replacement, payloads[0], loop._LoopState)
    with patch("tools.calls.handle_function_call", side_effect=AssertionError("tool must not replay")):
        result = drive_turn_loop(replacement, saved)
    assert result["final_response"] == "Finished from the completed result."
    assert result["api_calls"] == 2
    assert replacement.client.chat.completions.create.call_count == 1
    assert [row["content"] for row in result["messages"] if row["role"] == "user"] == ["Read then finish."]
    request = replacement.client.chat.completions.create.call_args.kwargs
    assert any(row.get("tool_call_id") == "original-tool" and "completed original result" in row["content"] for row in request["messages"])
    assert replacement._current_turn_id == original._current_turn_id
    assert replacement._user_turn_count == original._user_turn_count
    assert request["tools"] == original.tools
    if meter_enabled:
        tool_rows = [row for row in request["messages"] if row.get("role") == "tool"]
        assert sum(row["content"].count("[meter]") for row in tool_rows) == 1
    assert effects == ["read"]
