"""Regression tests for interactive session model coercion under enforce_subscription_only."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.pool_llm_route import coerce_managed_subscription_target, enforce_subscription_pool_route
from tui_gateway import server


def test_coerce_managed_subscription_target_maps_legacy_models() -> None:
    cfg = {
        "model_routing": {
            "enabled": True,
            "enforce_subscription_only": True,
            "routes": {
                "deep": [{"provider": "anthropic", "model": "claude-fable-5-2"}],
                "standard": [{"provider": "anthropic", "model": "claude-sonnet-5-5"}],
                "fast": [{"provider": "anthropic", "model": "claude-haiku-5-5"}],
            },
        }
    }
    assert coerce_managed_subscription_target("claude-opus-5-5", cfg) == "class:deep"
    assert coerce_managed_subscription_target("anthropic/claude-fable-5-2", cfg) == "class:deep"
    assert coerce_managed_subscription_target("claude-sonnet-5-5", cfg) == "class:standard"
    assert coerce_managed_subscription_target("claude-haiku-5-5", cfg) == "class:fast"
    assert coerce_managed_subscription_target("some-unknown-model", cfg) == "auto"


def test_coerce_managed_subscription_target_preserves_fail_closed_cases() -> None:
    enforced = {"model_routing": {"enabled": True, "enforce_subscription_only": True}}
    disabled = {"model_routing": {"enabled": False, "enforce_subscription_only": True}}
    unmanaged = {"model_routing": {"enabled": True, "enforce_subscription_only": False}}

    # Already automatic classes: untouched.
    for cls in ("auto", "class:fast", "class:standard", "class:deep", ""):
        assert coerce_managed_subscription_target(cls, enforced) is None
    # Paid / non-automatic class selector: must NOT be coerced (stays fail-closed).
    assert coerce_managed_subscription_target("class:carbon", enforced) is None
    # Disabled routing with enforce_subscription_only=True: must NOT be coerced.
    assert coerce_managed_subscription_target("claude-opus-5-5", disabled) is None
    # Unmanaged home: untouched.
    assert coerce_managed_subscription_target("claude-opus-5-5", unmanaged) is None
    # HERMES_LLM_BYPASS=1 still fails closed even after coercion.
    coerced = coerce_managed_subscription_target("claude-opus-5-5", enforced)
    assert coerced == "class:deep"
    with pytest.raises(ValueError, match="cannot be bypassed"):
        enforce_subscription_pool_route(coerced, None, enforced, env={"HERMES_LLM_BYPASS": "1"})


def test_server_resolve_agent_model_runtime_coerces_persisted_legacy_session(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict] = []
    cfg = {
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "model_routing": {"enabled": True, "enforce_subscription_only": True},
    }
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("claude-opus-5-5", "anthropic"))
    monkeypatch.setattr(server, "_resolve_startup_runtime", lambda: ("claude-opus-5-5", "anthropic"))

    def _fake_resolve(resolve_kwargs=None):
        captured.append(dict(resolve_kwargs or {}))
        return server._RuntimeFallbackResolution(
            {"provider": "pool-llm", "base_url": "http://127.0.0.1:8765/v1", "api_key": "pool", "api_mode": "anthropic_messages"},
            None,
            False,
        )

    monkeypatch.setattr(server, "_resolve_runtime_with_fallback", _fake_resolve)

    # Case 1: Resumed session row with legacy concrete model + direct Anthropic base_url.
    model, runtime = server._resolve_agent_model_runtime(
        {
            "model": "claude-opus-5-5",
            "provider": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key": "sk-old",
            "api_mode": "anthropic_messages",
        },
        None,
    )
    assert model == "class:deep"
    assert runtime["provider"] == "pool-llm"
    assert runtime["base_url"] == "http://127.0.0.1:8765/v1"
    assert captured[-1] == {"requested": "pool-llm", "target_model": "class:deep"}

    # Case 2: New session inheriting concrete model.default from config.
    model2, runtime2 = server._resolve_agent_model_runtime(None, None)
    assert model2 == "class:deep"
    assert runtime2["provider"] == "pool-llm"
    assert captured[-1] == {"requested": "pool-llm", "target_model": "class:deep"}


@pytest.mark.parametrize("provider", ["pool-llm", "hermes-llm", "auto"])
@pytest.mark.parametrize("enforced", [True, False])
def test_resumed_pool_runtime_uses_current_host(monkeypatch, provider, enforced):
    from agent.pool_llm_route import ensure_pool_llm_turn_runtime

    cfg = {
        "model": {"default": "class:standard", "provider": "pool-llm"},
        "model_routing": {"enabled": True, "enforce_subscription_only": enforced},
    }
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    monkeypatch.setenv("HERMES_LLM_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("HERMES_LLM_TOKEN", "current-host-token")
    monkeypatch.delenv("HERMES_LLM_BYPASS", raising=False)
    persisted = {
        "model": "class:standard", "provider": provider,
        "base_url": "http://100.104.201.88:8765",
        "api_key": "previous-host-token", "api_mode": "anthropic_messages",
    }

    model, runtime = server._resolve_agent_model_runtime(persisted, None)

    assert model == "class:standard"
    assert runtime["provider"] == "pool-llm"
    assert runtime["base_url"].removesuffix("/v1") == "http://127.0.0.1:8765"
    assert runtime["api_key"] == "current-host-token"
    # Exercise the same managed fence used at agent initialization / each turn.
    routed_model, routed = ensure_pool_llm_turn_runtime(model, runtime, cfg)
    assert routed_model == model
    assert routed["base_url"].removesuffix("/v1") == "http://127.0.0.1:8765"
    assert persisted["base_url"] == "http://100.104.201.88:8765"


def test_server_current_model_runtime_coerces_legacy_default_before_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str | None, str | None]] = []
    cfg = {
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "model_routing": {"enabled": True, "enforce_subscription_only": True},
    }
    monkeypatch.setattr(server, "_resolve_model", lambda: "claude-opus-5-5")
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)

    import hermes_cli.runtime_provider as rp

    def _fake_rp(*, requested=None, target_model=None, **_kwargs):
        seen.append((requested, target_model))
        return {"provider": "pool-llm", "base_url": "http://127.0.0.1:8765/v1", "api_key": "pool"}

    monkeypatch.setattr(rp, "resolve_runtime_provider", _fake_rp)

    provider, current_model, base_url, api_key = server._current_model_runtime(None, "")
    assert (provider, current_model, base_url, api_key) == (
        "pool-llm",
        "class:deep",
        "http://127.0.0.1:8765/v1",
        "pool",
    )
    assert seen == [(None, "class:deep")]


def test_server_sync_agent_model_with_config_does_not_revert_coerced_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = {
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "model_routing": {"enabled": True, "enforce_subscription_only": True},
    }
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("claude-opus-5-5", "anthropic"))
    switches: list[str] = []
    monkeypatch.setattr(server, "_apply_model_switch", lambda *_a, **_kw: switches.append("called"))

    session = {"agent": SimpleNamespace(model="class:deep", provider="pool-llm")}
    server._sync_agent_model_with_config("sid-1", session)

    assert switches == []
    assert session["config_model_seen"] == ("class:deep", "pool-llm")


def test_server_reset_session_model_override_uses_coerced_target(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = {
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "model_routing": {"enabled": True, "enforce_subscription_only": True},
    }
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("claude-opus-5-5", "anthropic"))
    monkeypatch.setattr(server, "_persist_live_session_runtime", lambda _s: None)
    monkeypatch.setattr(server, "_emit_session_info", lambda _sid, _s: None)
    switched_raw: list[str] = []
    monkeypatch.setattr(
        server,
        "_apply_model_switch",
        lambda _sid, _session, raw, **_kw: switched_raw.append(raw),
    )

    session = {
        "agent": SimpleNamespace(model="class:fast", provider="pool-llm"),
        "model_override": {"model": "class:fast", "provider": "pool-llm"},
    }
    out = server._reset_session_model_override("sid-1", session)

    assert out["value"] == "class:deep"
    assert switched_raw == ["class:deep --provider pool-llm"]
