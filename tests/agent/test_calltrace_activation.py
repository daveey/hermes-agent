"""Calltrace activation precedence without exposing raw payloads to routed profiles."""
from types import SimpleNamespace

import pytest

from agent.calltrace_hooks import recorder
from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context
from agent.secret_scope import reset_multiplex_context, set_multiplex_context
from hermes_cli.config_defaults import DEFAULT_CONFIG
from gateway.run import _profile_runtime_scope


@pytest.mark.parametrize("worker,setting,override,expected", [
    (False, None, None, False),
    (True, None, None, True),
    (True, False, None, False),
    (False, True, None, True),
    (False, False, "1", True),
    (True, True, "0", False),
    (True, None, "invalid", True),
    (False, None, "invalid", False),
])
def test_activation_precedence(tmp_path, monkeypatch, worker, setting, override, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_CALLTRACE", raising=False)
    if worker:
        monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "card")
    if override is not None:
        monkeypatch.setenv("HERMES_CALLTRACE", override)
    agent = SimpleNamespace(session_cwd=str(tmp_path / "work"))
    section = dict(DEFAULT_CONFIG["agent"])
    if setting is not None:
        section["calltrace"] = setting
    recorder.configure(agent, {"agent": section})
    assert (agent._calltrace is not None) is expected
    assert not (tmp_path / "profile").exists(), "Activation must not open trace files"


def test_worker_identity_and_environment_do_not_leak_into_other_contexts(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "parent-card")
    monkeypatch.setenv("HERMES_CALLTRACE", "1")
    agent = SimpleNamespace(session_cwd=str(tmp_path / "work"))
    token = set_multiplex_context(True)
    try:
        recorder.configure(agent, {"agent": {"calltrace": False}})
        assert agent._calltrace is None
        recorder.configure(agent, {"agent": dict(DEFAULT_CONFIG["agent"])})
        assert agent._calltrace is None
        monkeypatch.setenv("HERMES_CALLTRACE", "0")
        recorder.configure(agent, {"agent": {"calltrace": True}})
        assert agent._calltrace is not None
    finally:
        reset_multiplex_context(token)
    monkeypatch.delenv("HERMES_CALLTRACE")
    with non_dispatcher_owned_context():
        recorder.configure(agent, {"agent": dict(DEFAULT_CONFIG["agent"])})
    assert agent._calltrace is None
    with delegated_child_context():
        recorder.configure(agent, {"agent": dict(DEFAULT_CONFIG["agent"])})
    assert agent._calltrace is None


def test_foreign_profile_scope_ignores_process_activation(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "parent-card")
    monkeypatch.setenv("HERMES_CALLTRACE", "1")
    agent = SimpleNamespace(session_cwd=str(tmp_path / "work"))
    with _profile_runtime_scope(tmp_path / "foreign", hydrate_secrets=False):
        recorder.configure(agent, {"agent": {"calltrace": False}})
        assert agent._calltrace is None
        recorder.configure(agent, {"agent": dict(DEFAULT_CONFIG["agent"])})
        assert agent._calltrace is None
        monkeypatch.setenv("HERMES_CALLTRACE", "0")
        recorder.configure(agent, {"agent": {"calltrace": True}})
        assert agent._calltrace is not None
        assert agent._calltrace.home == (tmp_path / "foreign").resolve()
