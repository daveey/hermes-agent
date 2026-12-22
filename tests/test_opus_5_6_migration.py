"""Unit tests for Claude Opus 5.6 adapter, error recovery, pricing, and static catalog."""

from agent.anthropic_adapter import (
    _MANDATORY_THINKING_CLAUDE_SUBSTRINGS,
    _NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS,
    build_anthropic_kwargs,
)
from agent.error_classifier import _is_anthropic_thinking_rejection
from agent.usage_pricing import get_pricing_entry
from hermes_cli.models_catalog_static import OPENROUTER_MODELS, _PROVIDER_MODELS


def test_opus_5_6_mandatory_thinking_and_no_forced_tool_choice() -> None:
    assert "claude-opus-5-6" in _MANDATORY_THINKING_CLAUDE_SUBSTRINGS
    assert "claude-opus-5-6" in _NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS
    tools = [{"type": "function", "function": {"name": "bash", "description": "run", "parameters": {"type": "object"}}}]
    kw_req = build_anthropic_kwargs(
        model="claude-opus-5-6",
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        max_tokens=16384,
        reasoning_config=None,
        tool_choice="required",
    )
    assert kw_req["tool_choice"] == {"type": "auto"}
    kw_named = build_anthropic_kwargs(
        model="claude-opus-5-6",
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        max_tokens=16384,
        reasoning_config=None,
        tool_choice="bash",
    )
    assert kw_named["tool_choice"] == {"type": "auto"}


def test_bound_to_different_conversation_classified_without_thinking_word() -> None:
    assert _is_anthropic_thinking_rejection("block is bound to a different conversation") is True
    assert _is_anthropic_thinking_rejection("thinking block is bound to a different conversation") is True


def test_opus_5_6_pricing_and_catalog() -> None:
    p = get_pricing_entry("claude-opus-5-6", provider="anthropic")
    assert p is not None
    assert float(p.input_cost_per_million) == 4.0
    assert float(p.output_cost_per_million) == 20.0
    assert "claude-opus-5-6" in _PROVIDER_MODELS["anthropic"]
    assert "global.anthropic.claude-opus-5-6" in _PROVIDER_MODELS["bedrock"]
    assert any(mid == "anthropic/claude-opus-5.6" for mid, _ in OPENROUTER_MODELS)
