"""Restart-codec unit proofs, not daemon/Fleet UPDATE acceptance."""
import json
from collections import deque
from types import SimpleNamespace

import pytest

from agent.conversation_loop import _LoopState
from agent.iteration_budget import IterationBudget
from agent.tool_guardrails import ToolCallGuardrailController, ToolCallSignature
from agent.update_checkpoint.state import capture, restore
from agent.update_checkpoint.values import decode, encode


def fixture():
    history = {"role": "user", "content": "old", "_db_persisted": True}
    messages = [history, {"role": "assistant", "content": "old reply"},
                {"role": "user", "content": "original request", "api_content": "exact request"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "call", "function": {"name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "content": "original result", "tool_call_id": "call", "_db_persisted": True}]
    state = _LoopState(user_message="original request", system_message="exact system", moa_config=None,
                       original_user_message="original request", conversation_history=[history], effective_task_id="task",
                       turn_id="original-turn", _should_review_memory=False, _plugin_user_context=None, _ext_prefetch_cache=None,
                       messages=messages, active_system_prompt="exact system", current_turn_user_idx=2,
                       _preflight_compression_blocked=False, max_compression_attempts=3, api_call_count=1)
    agent = SimpleNamespace(session_id="original-session", model="model", provider="provider", requested_provider="provider",
                            base_url="http://127.0.0.1", api_mode="chat_completions", api_key="must-not-persist",
                            tools=[{"type": "function", "function": {"name": "read_file", "description": "original schema"}}],
                            valid_tool_names={"read_file"}, max_iterations=10, iteration_budget=IterationBudget(10),
                            _tool_guardrails=ToolCallGuardrailController(), context_compressor=SimpleNamespace(
                                model="model", provider="provider", base_url="http://127.0.0.1", api_mode="chat_completions",
                                context_length=10000, threshold_tokens=9000),
                            _run_budget_started_at=123.0, _turn_meter_request_id="original-turn:api:1",
                            session_api_calls=1, _cached_system_prompt="exact system", _delivered_interim_texts={"already shown"})
    # Complete explicit runtime: nullable cells are present, never inherited
    # silently from a replacement. Keep the real driver fixture as a separate
    # constructor/producer compatibility proof.
    from agent.update_checkpoint.runtime_values import BOOL_FIELDS, COUNT_FIELDS, TEXT_FIELDS
    defaults = {**dict.fromkeys(BOOL_FIELDS, False), **dict.fromkeys(COUNT_FIELDS, 0), **dict.fromkeys(TEXT_FIELDS),
                "max_tokens": None, "reasoning_config": None, "runtime_capabilities": {}, "request_overrides": {},
                "_cache_ttl": None, "enabled_toolsets": None, "disabled_toolsets": None, "_delegation_backend": "default",
                "run_budget_seconds": None, "_run_budget_started_at": None, "_last_turn_usage": None,
                "_usage_anchor": None, "_turn_base_usage_anchor": None, "_current_api_request_id": "original-turn:api:1",
                "session_estimated_cost_usd": 0.0, "session_cost_status": "unknown", "session_cost_source": "unknown",
                "_turn_file_mutation_paths": set(), "_delivered_interim_texts": set(), "_turn_failed_file_mutations": {},
                "_turn_tool_tally": {"attempted": 1, "refused": 0, "refused_names": []}, "_persist_user_message_idx": 2,
                "_persist_user_message_override": None, "_persist_user_message_timestamp": None, "_turn_author": None,
                "_current_turn_timestamp": 100.0, "_current_turn_id": state.turn_id}
    for name, value in defaults.items():
        if not hasattr(agent, name):
            setattr(agent, name, value)
    agent.iteration_budget.consume()
    signature = ToolCallSignature.from_call("read_file", {"path": "original"})
    agent._tool_guardrails._exact_failure_counts[signature] = 2
    agent._tool_guardrails._call_history.append((signature, "result-hash", False))
    return agent, state


def test_restart_preserves_loop_budget_prefix_history_aliases_and_guardrail_counters():
    agent, state = fixture()
    payload = json.loads(json.dumps(capture(agent, state)))
    assert "must-not-persist" not in json.dumps(payload)
    replacement, _ = fixture()
    replacement.tools[0]["function"]["description"] = "new default must not replace prefix"
    replacement.iteration_budget = IterationBudget(999)
    restored = restore(replacement, payload, _LoopState)
    assert restored.turn_id == "original-turn"
    assert restored.api_call_count == 1
    assert restored.messages == state.messages
    assert restored.conversation_history[0] is restored.messages[0]
    assert replacement.iteration_budget.snapshot() == {"max_total": 10, "used": 1}
    assert replacement._run_budget_started_at == 123.0
    assert replacement._turn_meter_request_id == "original-turn:api:1"
    assert replacement._tool_guardrails._exact_failure_counts == agent._tool_guardrails._exact_failure_counts
    assert replacement._tool_guardrails._call_history == agent._tool_guardrails._call_history
    assert replacement._delivered_interim_texts == {"already shown"}
    assert replacement.tools == agent.tools
    assert replacement._db_flush_scan_prefix is None
    assert replacement._flushed_db_message_ids == set()


@pytest.mark.parametrize("mutation", ["route", "session", "version", "tool", "budget"])
def test_restore_refuses_without_partial_agent_mutation(mutation):
    agent, state = fixture()
    payload = capture(agent, state)
    replacement, _ = fixture()
    {
        "route": lambda: setattr(replacement, "model", "different"),
        "session": lambda: payload.update(session_id="foreign"),
        "version": lambda: payload.update(version=99),
        "tool": lambda: setattr(replacement, "valid_tool_names", set()),
        "budget": lambda: payload["budget"].update(used=-1),
    }[mutation]()
    original_budget = replacement.iteration_budget
    with pytest.raises(ValueError):
        restore(replacement, payload, _LoopState)
    assert replacement.iteration_budget is original_budget


@pytest.mark.parametrize("mutation", ["missing_result", "counter_type", "unsupported_route", "credential_route",
                                     "compression", "compressor_absent", "destination_setter"])
def test_decoded_checkpoint_refuses_before_any_destination_mutation(mutation):
    agent, state = fixture()
    payload = capture(agent, state)
    replacement, _ = fixture()
    saved_loop, saved_agent, route = (decode(payload[key]) for key in ("loop", "agent", "route"))
    class RefusingDestination(SimpleNamespace):
        @property
        def tools(self):
            return []

        @tools.setter
        def tools(self, value):
            raise RuntimeError("cannot install tools")

    def unsupported_route():
        route["api_mode"] = replacement.api_mode = "codex_app_server"

    def credential_route():
        route["base_url"] = replacement.base_url = "https://user:secret@example.com"

    changes = {
        "missing_result": lambda: saved_loop["messages"].pop(),
        "counter_type": lambda: saved_loop.update(api_call_count="1"),
        "unsupported_route": unsupported_route,
        "credential_route": credential_route,
        "compression": lambda: saved_agent.update(compression_enabled=True),
        "compressor_absent": lambda: setattr(replacement, "context_compressor", None),
        "destination_setter": lambda: None,
    }
    changes[mutation]()
    if mutation == "destination_setter":
        replacement = RefusingDestination(**vars(replacement))
    payload.update(loop=encode(saved_loop), agent=encode(saved_agent), route=encode(route))
    before = vars(replacement).copy()
    compressor = replacement.context_compressor
    compressor_before = vars(compressor).copy() if compressor is not None else None
    with pytest.raises(ValueError):
        restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert vars(replacement).keys() == before.keys()
    assert all(vars(replacement)[key] is value for key, value in before.items())
    if compressor is not None:
        assert vars(compressor) == compressor_before


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "extra", "interrupt", "moa", "external", "unserializable"])
def test_capture_requires_complete_generic_post_tool_boundary(mutation):
    agent, state = fixture()
    {
        "missing": lambda: state.messages.pop(),
        "duplicate": lambda: state.messages.append(state.messages[-1].copy()),
        "extra": lambda: state.messages.append({"role": "user", "content": "recent input"}),
        "interrupt": lambda: setattr(agent, "_interrupt_requested", True),
        "moa": lambda: setattr(state, "moa_config", {"models": ["model"]}),
        "external": lambda: setattr(agent, "api_mode", "codex_app_server"),
        "unserializable": lambda: setattr(state, "_plugin_user_context", object()),
    }[mutation]()
    with pytest.raises(ValueError):
        capture(agent, state)


@pytest.mark.parametrize("value", [None, True, 4, 1.5, "text", [1], (1, 2), {1, 2}, frozenset({1}),
                                   deque([1, 2], maxlen=8), {ToolCallSignature("tool", "hash"): ("result", 2)}])
def test_closed_value_codec_roundtrips(value):
    restored = decode(json.loads(json.dumps(encode(value))))
    assert type(restored) is type(value)
    assert restored == value


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object(), lambda: None])
def test_closed_value_codec_refuses_arbitrary_runtime_objects(value):
    with pytest.raises(ValueError):
        encode(value)


@pytest.mark.parametrize("value", [{"max_total": 1, "used": True}, {"max_total": 1, "used": 2},
                                   {"max_total": -1, "used": 0}, {"max_total": 1}, []])
def test_invalid_budget_does_not_grant_iterations(value):
    with pytest.raises(ValueError):
        IterationBudget.from_snapshot(value)
