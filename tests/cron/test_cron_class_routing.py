"""Tests for subscription class routing (`class:*`) inside the cron scheduler."""

from __future__ import annotations


from types import SimpleNamespace
import pytest

from agent.class_routing import gateway as class_gateway
from cron import scheduler, scheduler_preflight

pytestmark = pytest.mark.usefixtures("cron_sqlite")


def _routing_cfg(*, enabled: bool = True, enforce: bool = True) -> dict:
    return {
        "cron": {"model": "class:standard", "model_provider": "auto"},
        "model": {"default": "claude-opus-5-5", "provider": "anthropic"},
        "fallback_providers": [{"provider": "openrouter", "model": "openrouter/test"}],
        "model_routing": {
            "enabled": enabled,
            "policy_version": 1,
            "allow_metered": False,
            "enforce_subscription_only": enforce,
            "routes": {
                "standard": [
                    {
                        "provider": "anthropic",
                        "model": "claude-sonnet-5-5",
                        "billing": "subscription",
                        "weight": 1,
                        "eligible": True,
                        "funding_verified": True,
                        "capabilities": {
                            "tools": True,
                            "vision": True,
                            "json": True,
                            "streaming": True,
                            "context_tokens": 1_000_000,
                        },
                    }
                ]
            },
        },
    }


def test_preflight_defers_class_selector_without_probing_openrouter(monkeypatch):
    def fail_resolve(**_kwargs):
        raise AssertionError("resolve_runtime_provider should not probe auto when deferred")

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", fail_resolve)
    monkeypatch.setattr(scheduler, "_job_fallback_chain", lambda _job, _cfg: [])
    reason = scheduler_preflight._preflight_check_provider_key({"id": "job1"}, _routing_cfg())
    assert reason is None


def test_preflight_defers_concrete_pin_when_managed_and_honors_cron_before_hermes_model(monkeypatch):
    def fail_resolve(**_kwargs):
        raise AssertionError("managed or class-routed config must defer OpenRouter auth probe")

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", fail_resolve)
    monkeypatch.setattr(scheduler, "_job_fallback_chain", lambda _job, _cfg: [])
    monkeypatch.setenv("HERMES_MODEL", "openrouter/paid-model")

    cfg = _routing_cfg(enabled=True, enforce=True)
    # Concrete pin under enforce_subscription_only=True still defers cleanly.
    assert scheduler_preflight._preflight_check_provider_key(
        {"id": "job1", "model": "claude-sonnet-5-5", "provider": "anthropic"}, cfg
    ) is None
    # cron.model (`class:standard`) takes precedence over HERMES_MODEL even when enforce=False.
    assert scheduler_preflight._preflight_check_provider_key(
        {"id": "job2"}, _routing_cfg(enabled=True, enforce=False)
    ) is None


def test_resolve_cron_agent_setup_resolves_class_route_and_binds_agent(monkeypatch):
    cfg = _routing_cfg()
    pool = SimpleNamespace(current=lambda: SimpleNamespace(auth_type="oauth"))
    captured = {}

    def fake_resolve_class_runtime(selector, provider, *, config=None, session_id=None,
                                   parent_session_id=None, requirements=None):
        captured["resolve"] = (selector, provider, session_id, requirements)
        return {
            "provider": "anthropic",
            "requested_provider": "auto",
            "api_key": "«redacted:sk-…»",
            "base_url": "https://api.anthropic.com",
            "api_mode": "anthropic_messages",
            "credential_pool": pool,
            "model": "claude-sonnet-5-5",
            "model_routing": {
                "selected_model": "claude-sonnet-5-5",
                "selected_provider": "anthropic",
                "billing_group": "subscription",
            },
        }

    monkeypatch.setattr(class_gateway, "resolve_class_runtime", fake_resolve_class_runtime)
    monkeypatch.setattr(class_gateway, "verify_class_runtime", lambda _rt, _meta: None)
    monkeypatch.setattr(scheduler, "_init_cron_mcp_tools", lambda _job_id: None)
    monkeypatch.setattr(scheduler, "_cron_preflight_enabled", lambda _cfg: False)

    jc = scheduler._CronJobConfig(cfg, "class:standard", cfg["model"], "auto")
    setup = scheduler._resolve_cron_agent_setup(
        {"id": "j-class", "name": "class-cron"}, "j-class", "class-cron", jc, "cron_j-class_1"
    )
    assert setup.blocked is None
    assert setup.model == "claude-sonnet-5-5"
    assert setup.runtime["provider"] == "anthropic"
    assert setup.fallback_model == []
    assert setup.credential_pool is pool
    assert setup.class_route["metadata"]["selected_model"] == "claude-sonnet-5-5"
    assert captured["resolve"][:3] == ("class:standard", "auto", "cron_j-class_1")

    class FakeAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.model = kwargs["model"]
            self.provider = kwargs["provider"]
            self.api_key = kwargs["api_key"]
            self.base_url = kwargs["base_url"]
            self.api_mode = kwargs["api_mode"]
            self._credential_pool = kwargs["credential_pool"]
            self._fallback_chain = ["stale"]
            self._fallback_model = "stale"

    agent = scheduler._construct_cron_agent(
        FakeAgent, {"id": "j-class"}, cfg, setup, workdir=None, session_id="cron_j-class_1", session_db=None
    )
    assert agent._subscription_class_route is setup.class_route
    assert agent._fallback_chain == []
    assert agent._fallback_model is None


def test_resolve_cron_agent_setup_rejects_disabled_malformed_and_unregistered_managed(monkeypatch):
    monkeypatch.setattr(scheduler, "_cron_preflight_enabled", lambda _cfg: False)

    disabled_cfg = _routing_cfg(enabled=False, enforce=False)
    with pytest.raises(RuntimeError, match="Model class routing is disabled"):
        scheduler._resolve_cron_agent_setup(
            {"id": "j-off"}, "j-off", "off-cron",
            scheduler._CronJobConfig(disabled_cfg, "class:standard", disabled_cfg["model"], "auto"),
            "cron_j-off_1",
        )

    malformed_cfg = {**_routing_cfg(), "model_routing": "not-a-dict"}
    with pytest.raises(RuntimeError, match="model_routing must be a mapping"):
        scheduler._resolve_cron_agent_setup(
            {"id": "j-bad"}, "j-bad", "bad-cron",
            scheduler._CronJobConfig(malformed_cfg, "claude-sonnet-5-5", malformed_cfg["model"], "anthropic"),
            "cron_j-bad_1",
        )

    managed_cfg = _routing_cfg(enabled=True, enforce=True)
    for bad_job, bad_model, bad_provider in (
        ({"id": "j-pin", "model": "gpt-4o", "provider": "openrouter"}, "gpt-4o", "openrouter"),
        ({"id": "j-url", "model": "gpt-4o", "provider": "custom", "base_url": "http://127.0.0.1:8000/v1"}, "gpt-4o", "custom"),
    ):
        with pytest.raises(RuntimeError, match="unregistered or ambiguous concrete pin"):
            scheduler._resolve_cron_agent_setup(
                bad_job, bad_job["id"], bad_job["id"],
                scheduler._CronJobConfig(managed_cfg, bad_model, managed_cfg["model"], bad_provider),
                "cron_pin_1",
            )


def test_run_job_propagates_session_id_and_preserves_star_args_monkeypatches(monkeypatch):
    seen = {}

    class FakeAgent:
        def __init__(self, **_kwargs):
            self.session_id = _kwargs["session_id"]

    setup_calls = []

    def star_args_setup(*args):
        setup_calls.append(args)
        return scheduler._CronAgentSetup(
            model="claude-sonnet-5-5",
            runtime={"provider": "anthropic", "api_key": "k", "base_url": "u", "api_mode": "m"},
        )

    monkeypatch.setattr(scheduler, "_resolve_cron_agent_setup", star_args_setup)
    monkeypatch.setattr(scheduler, "_prepare_job_prompt", lambda *_a, **_kw: (None, "hello"))
    monkeypatch.setattr(scheduler, "_reload_dotenv_and_publish_delivery_target", lambda _job: None)
    monkeypatch.setattr(scheduler, "_load_cron_job_config",
                        lambda _job, _jid, _jname: scheduler._CronJobConfig({}, "claude-sonnet-5-5", {}, "anthropic"))
    monkeypatch.setattr(scheduler, "_open_cron_session_db", lambda _job: None)
    monkeypatch.setattr(scheduler, "_run_agent_with_watchdog", lambda *_a, **_kw: {
        "final_response": "ok", "messages": [], "api_calls": 1, "completed": True, "failed": False,
    })
    monkeypatch.setattr(scheduler, "_final_response_from_result", lambda res, *_a: res["final_response"])
    monkeypatch.setattr(scheduler, "_teardown_cron_agent", lambda _agent, _jid: None)
    monkeypatch.setattr("cron.scheduler_session_cleanup._end_suppressed_cron_session", lambda *_a, **_kw: None)
    monkeypatch.setattr("gateway.session_cron.current_execution",
                        lambda: (SimpleNamespace(persistence=None), "canon-sid-1", "j1", "exec1"))
    import run_agent
    monkeypatch.setattr(run_agent, "AIAgent", FakeAgent)
    monkeypatch.setattr(scheduler, "_construct_cron_agent",
                        lambda cls, _job, _cfg, _setup, **kw: seen.setdefault("agent", cls(**kw)))

    ok, _doc, resp, err = scheduler.run_job({"id": "j1", "prompt": "hi"}, execution_id="exec1")
    assert ok is True and resp == "ok" and err is None
    assert setup_calls and setup_calls[0][-1] == "canon-sid-1"
    assert seen["agent"].session_id == "canon-sid-1"


def test_run_job_end_to_end_resolves_class_route_and_binds_agent(monkeypatch):
    cfg = _routing_cfg()
    pool = SimpleNamespace(current=lambda: SimpleNamespace(auth_type="oauth"))
    created = {}

    def fake_resolve_class_runtime(selector, provider, *, config=None, session_id=None,
                                   parent_session_id=None, requirements=None):
        created["resolved"] = (selector, provider, session_id)
        return {
            "provider": "anthropic",
            "requested_provider": "auto",
            "api_key": "«redacted:sk-…»",
            "base_url": "https://api.anthropic.com",
            "api_mode": "anthropic_messages",
            "credential_pool": pool,
            "model": "claude-sonnet-5-5",
            "model_routing": {
                "selected_model": "claude-sonnet-5-5",
                "selected_provider": "anthropic",
                "billing_group": "subscription",
            },
        }

    class FakeAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.session_id = kwargs["session_id"]
            self.model = kwargs["model"]
            self.provider = kwargs["provider"]
            self.api_key = kwargs["api_key"]
            self.base_url = kwargs["base_url"]
            self.api_mode = kwargs["api_mode"]
            self._credential_pool = kwargs["credential_pool"]
            self._fallback_chain = ["stale"]
            self._fallback_model = "stale"
            created["agent"] = self

    monkeypatch.setattr(class_gateway, "resolve_class_runtime", fake_resolve_class_runtime)
    monkeypatch.setattr(class_gateway, "verify_class_runtime", lambda _rt, _meta: None)
    monkeypatch.setattr(scheduler, "_init_cron_mcp_tools", lambda _job_id: None)
    monkeypatch.setattr(scheduler, "_cron_preflight_enabled", lambda _cfg: True)
    monkeypatch.setattr(scheduler, "_prepare_job_prompt", lambda *_a, **_kw: (None, "hello"))
    monkeypatch.setattr(scheduler, "_reload_dotenv_and_publish_delivery_target", lambda _job: None)
    monkeypatch.setattr(scheduler, "_load_cron_job_config",
                        lambda _job, _jid, _jname: scheduler._CronJobConfig(cfg, "class:standard", cfg["model"], "auto"))
    monkeypatch.setattr(scheduler, "_open_cron_session_db", lambda _job: None)
    monkeypatch.setattr(scheduler, "_resolve_job_reasoning_config", lambda *_a: None)
    monkeypatch.setattr(scheduler, "_run_agent_with_watchdog", lambda *_a, **_kw: {
        "final_response": "ok", "messages": [], "api_calls": 1, "completed": True, "failed": False,
    })
    monkeypatch.setattr(scheduler, "_final_response_from_result", lambda res, *_a: res["final_response"])
    monkeypatch.setattr(scheduler, "_teardown_cron_agent", lambda _agent, _jid: None)
    monkeypatch.setattr("cron.scheduler_session_cleanup._end_suppressed_cron_session", lambda *_a, **_kw: None)
    monkeypatch.setattr("gateway.session_cron.current_execution",
                        lambda: (SimpleNamespace(persistence=None), "canon-sid-2", "j2", "exec2"))
    import run_agent
    monkeypatch.setattr(run_agent, "AIAgent", FakeAgent)

    ok, _doc, resp, err = scheduler.run_job({"id": "j2", "prompt": "hi"}, execution_id="exec2")
    assert ok is True and resp == "ok" and err is None
    assert created["resolved"] == ("class:standard", "auto", "canon-sid-2")
    assert created["agent"].model == "claude-sonnet-5-5"
    assert created["agent"]._fallback_chain == []
    assert created["agent"]._subscription_class_route["metadata"]["selected_model"] == "claude-sonnet-5-5"


from tests._fixtures import routing_state as routing_oracle

@pytest.fixture(autouse=True)
def _local_routing_oracle(monkeypatch):
    from agent.class_routing import selection, state
    monkeypatch.setattr(selection, "RoutingState", routing_oracle.RoutingState)
    monkeypatch.setattr(state, "RoutingState", routing_oracle.RoutingState)
