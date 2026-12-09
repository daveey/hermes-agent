"""Real config loading and route precedence for independent child reasoning effort."""
from types import SimpleNamespace

import pytest

from agent.subagents.config import ResolvedReasoning, _child_reasoning, _load_config


@pytest.mark.parametrize("setting,expected", [
    (None, {"enabled": True, "effort": "medium"}),
    ("", {"enabled": True, "effort": "medium"}),
    ("reasoning_effort: ''", {"enabled": True, "effort": "medium"}),
    ("reasoning_effort: null", {"enabled": True, "effort": "medium"}),
    ("reasoning_effort: low", {"enabled": True, "effort": "low"}),
    ("reasoning_effort: false", {"enabled": False}),
    ("reasoning_effort: typo", {"enabled": True, "effort": "medium"}),
])
def test_child_effort_from_real_yaml(tmp_path, monkeypatch, setting, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = "{}\n" if setting is None else "delegation:\n" + ("  " + setting + "\n" if setting else "  {}\n")
    (tmp_path / "config.yaml").write_text(config)
    parent = SimpleNamespace(reasoning_config={"enabled": True, "effort": "high"})
    loaded = _load_config()
    assert _child_reasoning(parent, loaded, None) == expected
    if setting is None:
        assert loaded["reasoning_effort"] == "medium"


@pytest.mark.parametrize("route,expected", [
    ("high", {"enabled": True, "effort": "high"}),
    (False, {"enabled": False}),
    (ResolvedReasoning(None), None),
    (ResolvedReasoning({"enabled": False}), {"enabled": False}),
])
def test_explicit_route_and_profile_effort_win(route, expected):
    assert _child_reasoning(SimpleNamespace(), {"reasoning_effort": "low"}, route) == expected
