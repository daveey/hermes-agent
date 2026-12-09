"""Resolve delegated model classes before the real child construction boundary."""
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import hermes_yaml as yaml

from agent.class_routing.gateway import verify_agent_request
from agent.class_routing.policy import ModelRoutingError
from agent.subagents import spawn
from agent.subagents.config import _resolve_delegation_credentials
from hermes_constants import get_hermes_home
from tests.tools.test_delegate import _make_mock_parent


def _config(*, managed=True, enabled=True):
    return {
        "model": {"context_length": 100000},
        "delegation": {"model": "class:standard", "fallback_providers": [
            {"provider": "openrouter", "model": "paid-fallback"}]},
        "model_routing": {"enabled": enabled, "enforce_subscription_only": managed,
            "routes": {"standard": [dict(provider="anthropic", model="claude-sonnet-4-5",
                billing="subscription", weight=1, eligible=True, funding_verified=True,
                capabilities={"tools": True, "streaming": True, "context_tokens": 200000})]}},
    }


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", "0")
    token = "sk-ant-oat-fixture"
    entry = SimpleNamespace(id="subscription", auth_type="oauth", access_token=token,
        runtime_api_key=token, source="manual", runtime_base_url="https://api.anthropic.com")
    pool = SimpleNamespace(entries=lambda: [entry], current=lambda: entry,
        select=lambda **kwargs: entry, has_available=lambda **kwargs: True)
    loads = []

    def load(provider, **kwargs):
        loads.append((get_hermes_home(), provider, kwargs))
        assert kwargs == {"allowed_auth_types": {"oauth"}}
        return pool

    monkeypatch.setattr("agent.credential_pool.load_pool", load)
    generic_pool = Mock(side_effect=AssertionError("generic pool must not replace subscription view"))
    monkeypatch.setattr(spawn, "_resolve_child_credential_pool", generic_pool)
    monkeypatch.setattr(spawn, "_reserve_child_transcript", lambda child: None)
    constructed = []

    def build(**kwargs):
        # A provider/client may never see a class marker, inherited credential or paid recovery chain.
        assert not kwargs["model"].startswith("class:")
        child = SimpleNamespace(**kwargs)
        child._credential_pool = kwargs.get("credential_pool")
        child._session_init_model_config = {}
        constructed.append(child)
        return child

    constructor = Mock(side_effect=build)
    monkeypatch.setattr("run_agent.AIAgent", constructor)
    parent = _make_mock_parent()
    parent.session_id = "parent-session"
    parent.acp_command = "parent-acp"
    parent.acp_args = []
    parent.request_overrides = {}
    parent._fallback_chain = [{"provider": "openrouter", "model": "parent-paid"}]
    parent._credential_pool = object()
    home = get_hermes_home()

    def configure(cfg, target=None):
        target = target or home
        target.mkdir(parents=True, exist_ok=True)
        (target / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

    def spawn_child(**kwargs):
        return spawn._build_child_agent(task_index=0, goal="class regression", context=None,
            toolsets=["file"], model=kwargs.pop("model", "class:standard"),
            max_iterations=10, task_count=1, parent_agent=parent, **kwargs)

    configure(_config())
    return SimpleNamespace(parent=parent, pool=pool, loads=loads, configure=configure,
        spawn=spawn_child, constructor=constructor, generic_pool=generic_pool, home=home)


@pytest.mark.parametrize("identity", ["generated", "reserved", "continuation"])
def test_model_only_class_resolves_and_binds_actual_child_identity(boundary, monkeypatch, identity):
    b = boundary
    creds = _resolve_delegation_credentials({"model": "class:standard"}, b.parent)
    assert creds["provider"] is None  # This must not become the parent's concrete provider pin.
    store = Mock(reserved_session_id="owner-reserved" if identity != "generated" else None)
    monkeypatch.setattr(spawn, "_open_child_session_db", lambda parent: store)
    child = b.spawn(model=creds["model"], override_provider=creds["provider"],
        session_id="continued-session" if identity == "continuation" else None)
    assert child.provider == "anthropic"
    assert child.model == "claude-sonnet-4-5"
    assert child.api_key == "sk-ant-oat-fixture"
    assert child.api_mode == "anthropic_messages"
    assert child.acp_command is None
    assert child.fallback_model is None
    assert child._fallback_chain == []
    assert child._credential_pool is b.pool
    assert child._subscription_class_route["pool"] is b.pool
    assert child.parent_session_id == b.parent.session_id
    if identity != "generated":
        assert child.session_id == ("continued-session" if identity == "continuation" else "owner-reserved")
    assert b.constructor.call_args.kwargs["session_id"] == child.session_id
    with sqlite3.connect(b.home / "model-routing.sqlite3") as db:
        assert db.execute("SELECT root FROM aliases WHERE session=?", (child.session_id,)).fetchone() == ("parent-session",)
    b.generic_pool.assert_not_called()
    verify_agent_request(child, {"model": child.model})
    with pytest.raises(ModelRoutingError, match="changed selected route"):
        verify_agent_request(child, {"model": "paid-fallback"})


@pytest.mark.parametrize("failure", ["disabled", "empty", "context", "provider-pin", "concrete-pin",
                                    "mismatched-pin", "unavailable-oauth"])
def test_class_failures_refuse_before_child_construction(boundary, monkeypatch, failure):
    b = boundary
    cfg = _config(enabled=failure != "disabled")
    if failure == "empty":
        cfg["model_routing"]["routes"]["standard"] = []
    if failure == "context":
        cfg["model"]["context_length"] = 300000
    b.configure(cfg)
    store = Mock(reserved_session_id="refused-child")
    monkeypatch.setattr(spawn, "_open_child_session_db", lambda parent: store)
    kwargs = {"override_provider": "anthropic"} if failure == "provider-pin" else {}
    if failure == "concrete-pin":
        kwargs["model"] = "unregistered-paid-model"
    if failure == "mismatched-pin":
        kwargs.update(model="claude-sonnet-4-5", override_provider="openai-codex")
    if failure == "unavailable-oauth":
        b.pool.has_available = lambda **kwargs: False
    with pytest.raises(ModelRoutingError):
        b.spawn(**kwargs)
    b.constructor.assert_not_called()
    b.generic_pool.assert_not_called()
    store.close.assert_called_once()


def test_profile_policy_and_oauth_pool_are_resolved_inside_child_scope(boundary, tmp_path):
    b = boundary
    b.configure(_config(enabled=False))
    profile = tmp_path / "child-profile"
    b.configure(_config(), profile)
    child = b.spawn(profile_home=profile)
    assert b.loads and all(home == profile for home, _, _ in b.loads)
    assert child._subscription_class_route["config"]["model"]["context_length"] == 100000
    assert get_hermes_home() == b.home


@pytest.mark.parametrize("managed", [False, True])
def test_worker_frozen_full_config_beats_live_disabled_policy(boundary, monkeypatch, managed):
    b = boundary
    b.configure(_config(enabled=False))
    monkeypatch.setattr("agent.safe_worker_policy.worker_config_snapshot", lambda: _config(managed=managed))
    child = b.spawn()
    assert child.model == "claude-sonnet-4-5"
    assert child._subscription_class_route["config"]["model_routing"]["enabled"] is True


def test_managed_registered_concrete_pin_uses_verified_subscription(boundary):
    child = boundary.spawn(model="claude-sonnet-4-5", override_provider="anthropic")
    assert child._credential_pool is boundary.pool
    assert child._subscription_class_route["metadata"]["selected_provider"] == "anthropic"


def test_unmanaged_inheritance_keeps_credentials_pool_and_recovery(boundary):
    b = boundary
    b.configure({})
    b.parent.acp_command = None
    b.generic_pool.side_effect = None
    b.generic_pool.return_value = b.parent._credential_pool
    child = b.spawn(model=None)
    assert child.provider == b.parent.provider
    assert child.model == b.parent.model
    assert child.api_key == b.parent.api_key
    assert child.fallback_model == b.parent._fallback_chain
    assert child._credential_pool is b.parent._credential_pool
    assert child._subscription_class_route is None
    assert b.loads == []


@pytest.mark.parametrize("matches", [True, False])
def test_continuation_checks_final_selected_endpoint(boundary, matches):
    from agent.subagents.resumable import endpoint_identity

    provider, url = ("anthropic", "https://api.anthropic.com") if matches else (
        "openai-codex", "https://chatgpt.com/backend-api/codex")
    expected = endpoint_identity(provider, url)
    if matches:
        child = boundary.spawn(session_id="continued", expect_endpoint=expected)
        assert child.provider == provider
    else:
        with pytest.raises(ValueError, match="conversation cannot continue"):
            boundary.spawn(session_id="continued", expect_endpoint=expected)
        boundary.constructor.assert_not_called()


def test_unresolved_class_presend_fence_remains_closed():
    with pytest.raises(ModelRoutingError, match="Unresolved model class"):
        verify_agent_request(SimpleNamespace(model="class:standard"), {"model": "class:standard"})


from tests._fixtures import routing_state as routing_oracle

@pytest.fixture(autouse=True)
def _local_routing_oracle(monkeypatch):
    from agent.class_routing import selection, state
    monkeypatch.setattr(selection, "RoutingState", routing_oracle.RoutingState)
    monkeypatch.setattr(state, "RoutingState", routing_oracle.RoutingState)
