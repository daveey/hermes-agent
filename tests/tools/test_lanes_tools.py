"""Lane tools preserve CP policy receipts and attribute the actual caller."""
import json
from unittest.mock import Mock

import pytest

from hermes_cli import control_plane
from hermes_cli.lanes import policy
from tools import lanes_tools
from tools.registry import invalidate_check_fn_cache, registry


@pytest.fixture
def cp(monkeypatch):
    fake = Mock(base_url="http://cp.invalid", api_token="test")
    fake.request.return_value = {"revision": 4, "max_concurrent_runs": None}
    monkeypatch.setattr(policy, "client", lambda: fake)
    return fake


def call(name, args=None):
    return json.loads(registry.dispatch(name, args or {}, session_id="session-1", task_id="not-session"))


def test_configured_url_gate(monkeypatch):
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "")
    assert not policy.configured()
    invalidate_check_fn_cache()
    assert registry.get_definitions(set(lanes_tools._HANDLERS), quiet=True) == []
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "http://cp.invalid")
    assert policy.configured()
    invalidate_check_fn_cache()
    assert {d["function"]["name"] for d in registry.get_definitions(set(lanes_tools._HANDLERS), quiet=True)} == set(lanes_tools._HANDLERS)
    assert all(registry.get_entry(name).check_fn is policy.configured for name in lanes_tools._HANDLERS)


def test_lane_selection_respects_explicit_platform_choices():
    from tools.toolsets import _get_platform_tools

    # Service-gating must not turn lane policy into an unremovable toolset.
    for selected in ([], ["web"]):
        config = {"platform_toolsets": {"cli": selected}}
        assert "lanes" not in _get_platform_tools(config, "cli")
    assert "lanes" in _get_platform_tools({"platform_toolsets": {"cli": ["lanes"]}}, "cli")


def test_config_url_and_env(monkeypatch):
    monkeypatch.setattr(control_plane, "_section", lambda config: {"url": "http://config.invalid"})
    for key in control_plane.URL_ENVS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(control_plane.aurora_env, "load_aurora_env_file", dict)
    assert policy.configured()
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://env.invalid")
    assert policy.client().base_url == "http://env.invalid"


def test_describe_returns_each_fresh_schema(cp):
    cp.request.side_effect = [
        {"schema_version": "test-v1", "switches": [{"key": "roles.preset"}]},
        {"schema_version": "test-v1", "switches": [{"key": "roles.enabled"}]},
        {"schema_version": "test-v2", "switches": []},
    ]
    first = call("lanes_describe")
    first["switches"].clear()
    assert call("lanes_describe")["switches"] == [{"key": "roles.enabled"}]
    assert call("lanes_describe")["schema_version"] == "test-v2"
    assert cp.request.call_count == 3
    cp.request.assert_called_with("GET", "/v1/lanes/policy/schema")


def test_view_preserves_effective_policy(cp):
    receipt = {"revision": 3, "max_concurrent_runs": None, "manager": {"cadence_minutes": 60},
               "switches": {"roles.preset": {"effective": "balanced", "overridden_by": None}}}
    cp.request.return_value = receipt
    assert call("lanes_view", {"lane": "one/two"}) == receipt
    cp.request.assert_called_with("GET", "/v1/lanes/one%2Ftwo/policy")
    cp.request.side_effect = [{"lanes": [{"name": "a"}, {"name": "b"}]}, receipt, receipt]
    assert len(call("lanes_view")["lanes"]) == 2


def test_set_attribution_and_null(cp, monkeypatch):
    monkeypatch.setattr(policy, "profile_name_for_home", lambda home: "research")
    assert call("lanes_set", {"lane": "a", "changes": {"max_concurrent_runs": None}, "reason": "clear",
                              "dry_run": True, "ttl_seconds": 60, "expected_revision": 3})["revision"] == 4
    cp.request.assert_called_once_with("PATCH", "/v1/lanes/a/policy", body={
        "actor": "agent:research:session-1", "changes": {"max_concurrent_runs": None},
        "reason": "clear", "dry_run": True, "ttl_seconds": 60, "expected_revision": 3})


@pytest.mark.parametrize("status", [403, 409, 422])
def test_full_error_body(cp, status):
    detail = {"detail": {"error": "cp-error", "policy": "x" * 1200, "max_concurrent_runs": None}}
    cp.request.side_effect = control_plane.ControlPlaneError("truncated", status=status, detail=detail)
    result = call("lanes_set", {"lane": "a", "changes": {"roles.preset": None}, "reason": "test", "expected_revision": 3, "dry_run": True})
    assert result["status"] == status
    assert result["detail"] == detail


def test_trigger_and_history(cp):
    call("lanes_trigger_role", {"lane": "a", "role": "scout", "idempotency_key": "one"})
    cp.request.assert_called_with("POST", "/v1/lanes/a/roles/scout/trigger",
                                  body={"actor": "agent:default:session-1", "idempotency_key": "one"})
    call("lanes_history", {"lane": "a", "limit": 7})
    cp.request.assert_called_with("GET", "/v1/lanes/a/policy/history", query={"limit": 7})


@pytest.mark.parametrize("changes,reason", [({"throttle.cap": 3}, "test"), ({"roles.preset": None}, "")])
def test_invalid_local_input_does_not_write(cp, changes, reason):
    assert "error" in call("lanes_set", {"lane": "a", "changes": changes, "reason": reason, "expected_revision": 3, "dry_run": True})
    cp.request.assert_not_called()

@pytest.mark.parametrize("missing", ["expected_revision", "dry_run"])
def test_set_requires_explicit_fence_and_mode(cp, missing):
    args = {"lane": "a", "changes": {"roles.preset": None}, "reason": "test",
            "expected_revision": 3, "dry_run": True}
    args.pop(missing)
    assert "error" in call("lanes_set", args)
    cp.request.assert_not_called()


@pytest.mark.parametrize("revision,mode", [(None, True), (True, True), (3.5, True),
                                           (3, None), (3, "false"), (3, 0)])
def test_set_rejects_invalid_fence_and_mode(cp, revision, mode):
    assert "error" in call("lanes_set", {"lane": "a", "changes": {"roles.preset": None},
        "reason": "test", "expected_revision": revision, "dry_run": mode})
    cp.request.assert_not_called()


def test_set_requires_real_session_and_ignores_actor_override(cp):
    args = {"lane": "a", "changes": {"roles.preset": None}, "reason": "test",
            "expected_revision": 3, "dry_run": False}
    result = json.loads(registry.dispatch("lanes_set", args, task_id="not-a-session"))
    assert "error" in result
    cp.request.assert_not_called()
    args["session_id"] = "spoofed"
    call("lanes_set", args)
    assert cp.request.call_args.kwargs["body"]["actor"] == "agent:default:session-1"
    assert cp.request.call_args.kwargs["body"]["dry_run"] is False
