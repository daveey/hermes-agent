"""Shell environment selection and the real config → child-process boundary."""

import json
import sys

import pytest

from agent.shell_env_policy import configured_env, filter_env
from terminal_backends.terminal_scope import (
    build_profile_terminal_scope, reset_terminal_scope, set_terminal_scope,
)


ENV = {
    "HOME": "/home/test", "PATH": "/bin", "LANG": "C.UTF-8", "LC_ALL": "C",
    "LC_CTYPE": "C", "LOGNAME": "test", "SHELL": "/bin/sh", "TERM": "dumb",
    "TMPDIR": "/tmp/test", "USER": "test", "TZ": "UTC", "HERMES_HOME": "/profile",
    "HERMES_CUSTOM": "context", "HERMES_API_TOKEN": "private", "api_key": "private",
    "MixedSecretName": "private", "SessionToken": "private", "EXTRA": "extra", "KEEP_ME": "keep",
}


@pytest.mark.parametrize("policy, expected", [
    (None, ENV),
    ({}, {k: v for k, v in ENV.items() if k not in {
        "HERMES_API_TOKEN", "api_key", "MixedSecretName", "SessionToken",
    }}),
    ({"inherit": "none"}, {}),
    ({"inherit": "core"}, {k: v for k, v in ENV.items() if k not in {
        "HERMES_API_TOKEN", "api_key", "MixedSecretName", "SessionToken", "EXTRA", "KEEP_ME",
    }}),
    ({"ignore_default_excludes": True}, ENV),
    ({"ignore_default_excludes": True, "exclude": ["*tOkEn", "keep_*"]},
     {k: v for k, v in ENV.items() if k not in {"HERMES_API_TOKEN", "SessionToken", "KEEP_ME"}}),
    ({"include_only": ["keep_?e", "*key"]}, {"KEEP_ME": "keep"}),
    ({"ignore_default_excludes": True, "include_only": ["*key"]}, {"api_key": "private"}),
    ({"inherit": "none", "exclude": ["*"], "include_only": ["NOTHING"],
      "set": {"API_KEY": "explicit", "PATH": "/custom"}}, {"API_KEY": "explicit", "PATH": "/custom"}),
    ({"set": {"HOME": "/override"}, "include_only": ["HOME"]}, {"HOME": "/override"}),
])
def test_filter_order_and_case_insensitive_globs(policy, expected):
    original = dict(ENV)
    assert filter_env(original, policy) == expected
    assert original == ENV


def test_invalid_inheritance_is_not_silently_accepted():
    with pytest.raises(ValueError, match="inherit"):
        filter_env(ENV, {"inherit": "everything"})


@pytest.mark.parametrize("policy", [None, {}, {"inherit": "none", "set": {"TEST_TOKEN": "explicit"}}])
def test_config_bridge_preserves_unset_and_explicit_overrides(tmp_path, monkeypatch, policy):
    from hermes_cli.config import apply_terminal_config_to_env

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(json.dumps({"terminal": {"shell_environment_policy": policy}}))
    bridged = apply_terminal_config_to_env(env={})
    for key, value in bridged.items():
        monkeypatch.setenv(key, value)
    token = set_terminal_scope(None)
    try:
        assert configured_env(ENV) == filter_env(ENV, policy)
    finally:
        reset_terminal_scope(token)


@pytest.mark.parametrize("policy", [None, {}, {"inherit": "none", "set": {"TEST_TOKEN": "explicit"}}])
def test_profile_config_controls_real_hook_child(tmp_path, monkeypatch, policy):
    from agent.shell_hooks import ShellHookSpec, _spawn

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TEST_TOKEN", "broker-value")
    monkeypatch.setenv("VISIBLE", "keep")
    terminal = {} if policy is None else {"shell_environment_policy": policy}
    (tmp_path / "config.yaml").write_text(json.dumps({"terminal": terminal}))
    script = tmp_path / "env.py"
    script.write_text(
        "import json, os\n"
        "print(json.dumps({k: os.environ.get(k) for k in ['TEST_TOKEN', 'VISIBLE']}))\n"
    )
    token = set_terminal_scope(build_profile_terminal_scope(tmp_path))
    try:
        result = _spawn(ShellHookSpec("pre_tool_call", f'"{sys.executable}" "{script}"'), "{}")
    finally:
        reset_terminal_scope(token)
    assert result["error"] is None
    assert result["returncode"] == 0
    expected_token = "broker-value" if policy is None else (policy.get("set") or {}).get("TEST_TOKEN")
    assert json.loads(result["stdout"]) == {
        "TEST_TOKEN": expected_token,
        "VISIBLE": "keep" if policy is None or policy == {} else None,
    }


def test_local_terminal_uses_owning_scope_without_filtering_other_helpers(tmp_path, monkeypatch):
    from terminal_backends.local import _make_run_env, build_subprocess_env

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TEST_TOKEN", "broker-value")
    (tmp_path / "config.yaml").write_text(json.dumps({"terminal": {"shell_environment_policy": {
        "inherit": "none", "set": {"TEST_TOKEN": "explicit", "VISIBLE": "override"},
    }}}))
    # A frozen routed scope must win over the launch process's bridge.
    monkeypatch.setenv("TERMINAL_SHELL_ENVIRONMENT_POLICY", '{"inherit":"all"}')
    token = set_terminal_scope(build_profile_terminal_scope(tmp_path))
    try:
        assert _make_run_env({}) == {"TEST_TOKEN": "explicit", "VISIBLE": "override"}
        assert build_subprocess_env(scrub_secrets=False)["TEST_TOKEN"] == "broker-value"
    finally:
        reset_terminal_scope(token)


def test_explicit_null_disables_inherited_profile_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text('{"terminal":{"shell_environment_policy":null}}')
    (tmp_path / ".env").write_text('TERMINAL_SHELL_ENVIRONMENT_POLICY={"inherit":"none"}\n')
    scope = build_profile_terminal_scope(tmp_path, env_overlay={
        "TERMINAL_SHELL_ENVIRONMENT_POLICY": '{"exclude":["*"]}',
    })
    token = set_terminal_scope(scope)
    try:
        assert configured_env(ENV) == ENV
    finally:
        reset_terminal_scope(token)


@pytest.mark.parametrize("raw", ['[]', '"all"', '{broken'])
def test_malformed_config_refuses_instead_of_inheriting(raw):
    token = set_terminal_scope({"TERMINAL_SHELL_ENVIRONMENT_POLICY": raw})
    try:
        with pytest.raises(ValueError):
            configured_env(ENV)
    finally:
        reset_terminal_scope(token)
