"""Cross-wire /model replay is a projection, never a rewrite of canonical history."""

import copy
import itertools
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.agent_runtime_helpers import copy_reasoning_content_for_api, sanitize_api_messages
from agent.codex_responses_adapter import _chat_messages_to_responses_input
from agent.message_sanitization import reasoning_replay_route
from agent.transports.anthropic import AnthropicTransport
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.turn_context import build_api_messages

ROUTES = {
    "codex_responses": ("openai", "gpt-source", "https://api.openai.com/v1"),
    "anthropic_messages": ("anthropic", "claude-source", "https://api.anthropic.com"),
    "chat_completions": ("openai", "gpt-chat", "https://api.openai.com/v1"),
}


def _history(source):
    assistant = {"role": "assistant", "content": "Checking", "tool_calls": [
        {"id": name, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
        for name in ("answered", "interrupted")
    ]}
    if source == "anthropic_messages":
        block = {"type": "thinking", "thinking": "private thought", "signature": "foreign-signature"}
        assistant["reasoning_details"] = [block]
        assistant["anthropic_content_blocks"] = [block, {"type": "text", "text": "Checking"}, *[
            {"type": "tool_use", "id": name, "name": "terminal", "input": {}}
            for name in ("answered", "interrupted")
        ]]
    elif source == "codex_responses":
        assistant["codex_reasoning_items"] = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "foreign-ciphertext"}]
    else:
        assistant["reasoning"] = "portable text"
    return [{"role": "user", "content": "check"}, assistant,
            {"role": "tool", "tool_call_id": "answered", "content": "ok"},
            {"role": "user", "content": "continue"}]


def _project(history, target):
    provider, model, url = ROUTES[target]
    agent = SimpleNamespace(api_mode=target, provider=provider, model=model, base_url=url,
                            ephemeral_system_prompt=None, _current_turn_timestamp=0)
    agent._reasoning_replay_route = lambda: reasoning_replay_route(target, provider, model, url)
    agent._copy_reasoning_content_for_api = partial(copy_reasoning_content_for_api, agent)
    agent._should_sanitize_tool_calls = lambda: False
    with patch("agent.image_replay.replay_for_agent"):
        messages, _ = build_api_messages(agent, history, current_turn_user_idx=len(history)-1,
                                        ext_prefetch_cache=None, plugin_user_context=None,
                                        moa_config=None, active_system_prompt="stable system")
    return sanitize_api_messages(messages)


def _wire(messages, target):
    provider, model, url = ROUTES[target]
    if target == "anthropic_messages":
        return AnthropicTransport().convert_messages(messages, base_url=url, model=model)[1]
    if target == "codex_responses":
        return _chat_messages_to_responses_input(messages)
    return ChatCompletionsTransport().convert_messages(messages, provider=provider, model=model, base_url=url)


def _assert_pairs(wire, target):
    if target == "anthropic_messages":
        calls = [b["id"] for m in wire for b in (m["content"] if isinstance(m["content"], list) else []) if b["type"] == "tool_use"]
        results = [b["tool_use_id"] for m in wire for b in (m["content"] if isinstance(m["content"], list) else []) if b["type"] == "tool_result"]
        errors = [b for m in wire for b in (m["content"] if isinstance(m["content"], list) else []) if b["type"] == "tool_result" and b["tool_use_id"] == "interrupted"]
        assert errors[0]["is_error"] is True
    elif target == "codex_responses":
        calls = [m["call_id"] for m in wire if m.get("type") == "function_call"]
        results = [m["call_id"] for m in wire if m.get("type") == "function_call_output"]
    else:
        calls = [tc["id"] for m in wire for tc in m.get("tool_calls", [])]
        results = [m["tool_call_id"] for m in wire if m.get("role") == "tool"]
    assert calls == results == ["answered", "interrupted"]
    assert "Result unavailable" in json.dumps(wire)


@pytest.mark.parametrize("source,target", list(itertools.permutations(ROUTES, 2)))
def test_six_directed_transitions_round_trip(source, target):
    history = _history(source)
    saved = copy.deepcopy(history)
    projected = _project(history, target)
    assert "foreign-signature" not in json.dumps(projected)
    assert "foreign-ciphertext" not in json.dumps(projected)
    _assert_pairs(_wire(projected, target), target)
    # Switching back projects the ORIGINAL history: no loss of the original provider's replay.
    returned = _project(history, source)
    if source == "anthropic_messages":
        assert "foreign-signature" in json.dumps(returned)
    if source == "codex_responses":
        assert "foreign-ciphertext" in json.dumps(returned)
    _assert_pairs(_wire(returned, source), source)
    assert history == saved


@pytest.mark.parametrize("target", ROUTES)
def test_inline_foreign_reasoning_blocks_are_removed_without_touching_user_data(target):
    foreign = {"type": "reasoning", "encrypted_content": "foreign-ciphertext"} if target == "anthropic_messages" else {
        "type": "thinking", "thinking": "private", "signature": "foreign-signature"}
    history = [{"role": "user", "content": "literal foreign-signature"},
               {"role": "assistant", "content": [foreign, {"type": "text", "text": "visible"}]},
               {"role": "user", "content": "continue"}]
    saved = copy.deepcopy(history)
    projected = _project(history, target)
    assert projected[2]["content"] == [{"type": "text", "text": "visible"}]
    assert projected[1]["content"] == "literal foreign-signature"
    assert history == saved


@pytest.mark.parametrize("source,target", list(itertools.permutations(ROUTES, 2)))
def test_cli_switch_queues_exact_harness_note_without_rewriting_history(source, target):
    from hermes_cli.cli_model_switch_mixin import _commit_model_switch
    from hermes_cli.model_switch import ModelSwitchResult

    old_provider, old_model, _ = ROUTES[source]
    provider, model, url = ROUTES[target]
    history = _history(source)
    saved = copy.deepcopy(history)
    cli = SimpleNamespace(model=old_model, provider=old_provider, api_mode=source,
                          base_url=url, api_key="", agent=None, conversation_history=history,
                          is_slash_worker=True)
    result = ModelSwitchResult(success=True, new_model=model, target_provider=provider,
                               api_mode=target, base_url=url)

    def stage(result, old):
        cli.model, cli.provider, cli.api_mode = result.new_model, result.target_provider, result.api_mode
        return True

    cli._stage_and_swap_model = stage
    with patch("cli._cprint"), patch("cli.HermesCLI._persist_model_switch_to_session"), \
         patch("hermes_cli.model_switch.resolve_display_context_length", return_value=None):
        _commit_model_switch(cli, result, persist_global=False)
    assert cli._pending_model_switch_note == (
        f"[harness] model switched from {old_model} to {model}; history converted to {target} "
        "and prior provider reasoning items were omitted.")
    assert history == saved


@pytest.mark.parametrize("source,target", list(itertools.permutations(ROUTES, 2)))
def test_context_selection_cannot_restore_foreign_reasoning(source, target):
    from agent.turn_request_assembly import assemble_api_request
    from unittest.mock import MagicMock

    history = _history(source)
    # A Responses item mistakenly embedded in content used to pass through to Anthropic.
    if source == "codex_responses":
        history[1]["content"] = [{"type": "reasoning", "encrypted_content": "foreign-ciphertext"},
                                 {"type": "text", "text": "Checking"}]
    saved = copy.deepcopy(history)
    provider, model, url = ROUTES[target]
    agent = SimpleNamespace(api_mode=target, provider=provider, model=model, base_url=url,
                            prefill_messages=[], tools=[], _use_prompt_caching=False,
                            context_compressor=None, _usage_anchor=None)
    agent._sanitize_api_messages = sanitize_api_messages
    agent._drop_thinking_only_and_merge_users = lambda messages, **kw: messages
    with patch("agent.turn_request_assembly.build_api_messages", return_value=(_project(history, target), "stable")), \
         patch("agent.conversation_loop._apply_context_engine_selection", return_value=copy.deepcopy(history)), \
         patch("agent.conversation_loop._midturn_request_pressure_tokens", return_value=0), \
         patch("agent.turn_context._agent_stale_thinking_on_wire", return_value=False), \
         patch("agent.turn_request_assembly.add_empty_response_retry_hint", return_value=""):
        result = assemble_api_request(
            agent, messages=history, current_turn_user_idx=len(history)-1, _ext_prefetch_cache=None,
            _plugin_user_context=None, moa_config=None, active_system_prompt="stable",
            original_user_message="continue", pending_moa_prepared_request=None, request_logger=MagicMock())
    wire = _wire(result.api_messages, target)
    assert "foreign-signature" not in json.dumps(wire)
    assert "foreign-ciphertext" not in json.dumps(wire)
    _assert_pairs(wire, target)
    assert history == saved


def test_same_chat_provider_preserves_portable_reasoning():
    history = _history("chat_completions")
    source = history[1]
    projected = copy.deepcopy(source)
    agent = SimpleNamespace(api_mode="chat_completions", _reasoning_replay_route=lambda: (False, frozenset({"reasoning"})))
    copy_reasoning_content_for_api(agent, source, projected)
    assert projected["reasoning"] == source["reasoning"]
