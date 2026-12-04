"""Regression tests for model×provider coherence across resume, persistence, and 404 classification."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import tui_gateway.server as gw_server
from agent.error_classifier import FailoverReason, classify_api_error
from agent.agent_runtime_helpers import _persist_switch_billing_route
from agent.turn_recovery import nonretryable_client_error_result
from tui_gateway.methods_session_model_guard import heal_conflicting_provider


def test_heal_conflicting_provider_recovers_native_provider():
    provider, conflicted = heal_conflicting_provider(
        "claude-opus-5-5", "gemini", is_routable=lambda p: p == "anthropic"
    )
    assert conflicted is True
    assert provider == "anthropic"


def test_heal_conflicting_provider_drops_when_canonical_not_routable():
    provider, conflicted = heal_conflicting_provider(
        "claude-opus-5-5", "gemini", is_routable=lambda _p: False
    )
    assert conflicted is True
    assert provider == ""


def test_heal_conflicting_provider_keeps_coherent_and_aggregator_pairs():
    assert heal_conflicting_provider("claude-opus-5-5", "anthropic") == ("anthropic", False)
    assert heal_conflicting_provider("claude-opus-5-5", "openrouter") == ("openrouter", False)


def test_stored_session_runtime_overrides_heals_conflicting_provider():
    row = {
        "model": "claude-opus-5-5",
        "billing_provider": "gemini",
        "billing_base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model_config": {
            "model": "claude-opus-5-5",
            "provider": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "api_mode": "gemini_native",
        },
    }
    with patch.object(gw_server, "_is_routable_provider", side_effect=lambda p: p in {"gemini", "anthropic"}):
        overrides = gw_server._stored_session_runtime_overrides(row)

    assert overrides["provider_override"] == "anthropic"
    assert overrides["model_override"] == {
        "model": "claude-opus-5-5",
        "provider": "anthropic",
        "base_url": None,
        "api_mode": None,
    }


def test_runtime_model_config_refuses_to_persist_conflicting_provider():
    agent = SimpleNamespace(
        model="claude-opus-5-5",
        provider="gemini",
        requested_provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_mode="gemini_native",
        reasoning_config=None,
        service_tier=None,
    )
    with patch.object(gw_server, "_is_routable_provider", side_effect=lambda p: p in {"gemini", "anthropic"}):
        cfg = gw_server._runtime_model_config(agent, {})

    assert cfg["model"] == "claude-opus-5-5"
    assert cfg["provider"] == "anthropic"
    assert "base_url" not in cfg
    assert "api_mode" not in cfg


def test_persist_switch_billing_route_skips_conflicting_pair():
    session_db = MagicMock()
    agent = SimpleNamespace(
        _session_db=session_db,
        session_id="sess-conflict",
        model="claude-opus-5-5",
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_mode="gemini_native",
    )
    with patch("agent.agent_runtime_helpers.agent_interface", return_value=None):
        _persist_switch_billing_route(agent)
    session_db.update_session_billing_route.assert_not_called()


def test_classify_gemini_404_model_not_found_is_non_retryable():
    class GeminiAPIError(Exception):
        def __init__(self, msg, status_code=404):
            super().__init__(msg)
            self.status_code = status_code

    err = GeminiAPIError(
        "Gemini HTTP 404 (NOT_FOUND): models/claude-opus-5-5 is not found for API version v1beta, "
        "or is not supported for generateContent. Call ModelService.ListModels to see the list of "
        "available models and their supported methods.",
        status_code=404,
    )
    classified = classify_api_error(err, provider="gemini", model="claude-opus-5-5")
    assert classified.reason == FailoverReason.model_not_found
    assert classified.retryable is False
    assert classified.should_fallback is True


def test_classify_bare_404_with_static_model_provider_conflict_is_model_not_found():
    class Bare404(Exception):
        status_code = 404

    classified = classify_api_error(Bare404("Not Found"), provider="gemini", model="claude-opus-5-5")
    assert classified.reason == FailoverReason.model_not_found
    assert classified.retryable is False


def test_nonretryable_model_not_found_skips_request_dump():
    agent = MagicMock()
    agent.verbose_logging = False
    agent._summarize_api_error.return_value = "models/claude-opus-5-5 is not found"

    class Bare404(Exception):
        status_code = 404

    api_error = Bare404("models/claude-opus-5-5 is not found for API version v1beta")
    classified = classify_api_error(api_error, provider="gemini", model="claude-opus-5-5")
    assert classified.reason == FailoverReason.model_not_found
    nonretryable_client_error_result(
        agent,
        api_error,
        classified,
        status_code=404,
        api_kwargs={"model": "claude-opus-5-5", "messages": []},
        api_messages=[],
        messages=[],
        conversation_history=None,
        api_call_count=1,
        approx_tokens=1000,
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="claude-opus-5-5",
    )
    agent._dump_api_request_debug.assert_not_called()
