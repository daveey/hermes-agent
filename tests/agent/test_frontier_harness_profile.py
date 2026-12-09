"""Slim tool selection and durable, offline harness A/B provenance."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


from agent.model_metadata import estimate_tokens_rough
from agent.system_prompt import _MINIMAL_HARNESS_MARKER
from run_agent import AIAgent
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session
from tools import toolsets


def test_preset_has_only_shell_and_pruning():
    assert set(toolsets.resolve_toolset("frontier_minimal")) == {"terminal", "context_prune"}
    assert "read_file" in toolsets.resolve_toolset("coding")


@pytest.mark.parametrize("connected", [False, True])
def test_mcp_server_named_like_stock_toolset_survives_slimming(connected, monkeypatch):
    from tools.registry import ToolRegistry

    registry = ToolRegistry()
    if connected:
        registry.register(
            name="mcp__web__ping", toolset="mcp-web", handler=lambda *a, **kw: "{}",
            schema={"name": "mcp__web__ping", "description": "Ping", "parameters": {"type": "object"}},
        )
        registry.register_toolset_alias("web", "mcp-web")
    monkeypatch.setattr("tools.registry.registry", registry)
    config = {"mcp_servers": {"web": {"command": "test"}}}
    selected = toolsets.harness_toolsets("frontier_minimal", ["coding", "web"], config, "cli")
    assert set(selected) == {"frontier_minimal", "mcp-web"}
    names = toolsets._select_tool_names(selected, None, True)
    assert "web_search" not in names
    assert ("mcp__web__ping" in names) == connected


@pytest.mark.parametrize("enabled", [None, [], ["safe"], ["coding", "kanban", "mcp-acme"]])
def test_standard_selection_unchanged(enabled):
    assert toolsets.harness_toolsets("standard", enabled, {}, "cli") is enabled


@pytest.mark.parametrize("enabled", [None, [], ["safe"], ["file"], ["coding", "skills", "kanban", "mcp-acme"]])
def test_minimal_coaching_can_preserve_configured_toolsets(enabled):
    config = {"agent": {"harness_preserve_toolsets": True}}
    assert toolsets.harness_toolsets("frontier_minimal", enabled, config, "cli") is enabled


@pytest.mark.parametrize("value", [False, None, "true", "false", 1])
def test_preserving_toolsets_requires_explicit_boolean(value):
    config = {"agent": {"harness_preserve_toolsets": value}}
    assert toolsets.harness_toolsets("frontier_minimal", ["coding"], config, "cli") == ["frontier_minimal"]


def test_real_minimal_agent_preserves_files_skills_and_lifecycle_on_refresh(tmp_path, monkeypatch):
    from agent.system_prompt import build_system_prompt_parts
    from agent.tool_snapshot import refresh_agent_mcp_tools

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "agent:\n  harness_profile: frontier_minimal\n  harness_preserve_toolsets: true\n"
        "  environment_probe: false\ntools:\n  tool_search:\n    enabled: false\n")
    agent = AIAgent(
        model="gpt-6.1-sol", api_key="test-key", provider="openrouter", base_url="https://example.invalid/v1",
        enabled_toolsets=["coding", "skills", "kanban", "terminal"], quiet_mode=True,
        skip_memory=True, skip_context_files=True,
    )
    try:
        expected = {"terminal", "read_file", "patch", "process_manage", "skill_view", "skills_list", "kanban_complete"}
        assert expected <= agent.valid_tool_names
        assert build_system_prompt_parts(agent)["stable"].startswith(_MINIMAL_HARNESS_MARKER)
        before = set(agent.valid_tool_names)
        refresh_agent_mcp_tools(agent, preserve_prefix=True)
        assert agent.valid_tool_names == before
        selected = toolsets.harness_toolsets("frontier_minimal", ["coding", "skills", "kanban"],
                                             {"agent": {"harness_preserve_toolsets": True}}, "cli")
        assert not toolsets._select_tool_names(selected, ["file", "kanban"], True) & {
            "read_file", "patch", "kanban_complete"}
    finally:
        agent.close()


@pytest.mark.parametrize("enabled", [["coding"], ["hermes-cli"], ["terminal", "file", "web"]])
def test_minimal_stock_surface_preserves_explicit_extensions(enabled, monkeypatch):
    monkeypatch.setitem(toolsets.TOOLSETS, "control_plane_test", toolsets._ts("Control plane", ["cp_test"]))
    selected = toolsets.harness_toolsets(
        "frontier_minimal", enabled + ["kanban", "mcp-acme", "control_plane_test"], {}, "cli")
    assert set(selected) == {"frontier_minimal", "kanban", "mcp-acme", "control_plane_test"}
    names = toolsets._select_tool_names(selected, None, True)
    assert {"terminal", "context_prune", "kanban_complete", "cp_test"} <= names
    assert not {"read_file", "write_file", "patch", "search_files", "process_manage"} & names


def test_implicit_defaults_keep_configured_mcp_and_kanban(monkeypatch):
    monkeypatch.setattr(toolsets, "_plugin_toolset_view", lambda: (set(), {}))
    config = {
        "platform_toolsets": {"cli": ["hermes-cli", "kanban", "acme"]},
        "mcp_servers": {"acme": {"command": "test"}, "excluded": {"command": "test"}},
    }
    selected = toolsets.harness_toolsets("frontier_minimal", None, config, "cli")
    assert set(selected) == {"frontier_minimal", "kanban", "acme"}
    config["platform_toolsets"]["cli"] = []
    assert toolsets.harness_toolsets("frontier_minimal", None, config, "cli") == []
    config["platform_toolsets"]["cli"] = ["hermes-cli", "no_mcp"]
    assert toolsets.harness_toolsets("frontier_minimal", None, config, "cli") == ["frontier_minimal"]


@pytest.mark.parametrize("selection", [[], ["safe"], ["file"]])
def test_slimming_never_grants_shell_to_nonexecuting_selection(selection):
    selected = toolsets.harness_toolsets("frontier_minimal", selection, {}, "cli")
    assert "terminal" not in toolsets._select_tool_names(selected, None, True)


@pytest.mark.parametrize("disabled", [["context_prune"], ["terminal"], ["file", "kanban"]])
def test_explicit_disables_still_win(disabled):
    names = toolsets._select_tool_names(["frontier_minimal", "kanban"], disabled, True)
    for toolset in disabled:
        assert not names & set(toolsets.resolve_toolset(toolset))


@pytest.mark.parametrize("profile,model,expected", [
    ("standard", "gpt-6.1-sol", "standard"),
    ("frontier_minimal", "gpt-5-mini", "frontier_minimal"),
    ("auto", "gpt-6.1-sol", "frontier_minimal"),
    ("auto", "gpt-5-mini", "standard"),
])
def test_real_agent_initialization_selects_surface(tmp_path, monkeypatch, profile, model, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"agent:\n  harness_profile: {profile}\n  environment_probe: false\n"
        "  disabled_toolsets: []\ntool_search:\n  enabled: false\n")
    agent = AIAgent(
        model=model, api_key="test-key", provider="openrouter", base_url="https://example.invalid/v1",
        enabled_toolsets=["coding"], quiet_mode=True, skip_memory=True, skip_context_files=True,
    )
    try:
        assert agent._resolved_harness_profile[1] == expected
        assert "terminal" in agent.valid_tool_names
        assert ("read_file" in agent.valid_tool_names) == (expected == "standard")
        if expected == "frontier_minimal":
            assert agent.valid_tool_names == {"terminal", "context_prune"}
    finally:
        agent.close()


@pytest.mark.parametrize("profile", ["standard", "frontier_minimal"])
@pytest.mark.parametrize("existing", [False, True])
def test_ensure_session_persists_profile_and_prompt_tokens(tmp_path, profile, existing):
    db = open_persistence(profile_scope(home=tmp_path))
    prompt = (_MINIMAL_HARNESS_MARKER if profile == "frontier_minimal" else "") + "A stable prompt."
    agent = AIAgent.__new__(AIAgent)
    agent._session_db = db
    agent.persistence = db
    agent._session_db_created = existing
    agent._cached_system_prompt = prompt
    agent._session_init_model_config = {"preserve_me": 42}
    agent._parent_session_id = None
    agent.session_id = "telemetry"
    agent.platform = "cli"
    agent.model = "gpt-6.1-sol"
    agent.tools = []
    agent._harness_profile = "standard" if profile == "frontier_minimal" else "frontier_minimal"
    if existing:
        seed_session(db, agent.session_id, "cli", model_config={"preserve_me": 42})
    try:
        agent._ensure_db_session()
        data = json.loads(session_row(db, agent.session_id)["model_config"])
        assert data["harness_profile"] == profile
        assert data["system_prompt_tokens"] == estimate_tokens_rough(prompt)
        assert data["prompt_token_count_method"] == "estimate_tokens_rough"
        assert data["preserve_me"] == 42
        first = dict(data)
        agent._harness_profile = "standard"
        agent.model = "gpt-5-mini"
        agent._ensure_db_session()
        assert json.loads(session_row(db, agent.session_id)["model_config"]) == first
    finally:
        db.close()


def test_telemetry_retries_and_updates_after_prompt_or_session_change():
    from agent.harness_telemetry import record_harness_telemetry
    db = SimpleNamespace(patch_session_model_config=Mock(side_effect=[RuntimeError("busy"), None, None, None]))
    agent = SimpleNamespace(
        _cached_system_prompt="prompt", _session_db=db, session_id="first", tools=[],
    )
    record_harness_telemetry(agent)
    assert not hasattr(agent, "_harness_telemetry_snapshot")
    record_harness_telemetry(agent)
    record_harness_telemetry(agent)
    assert db.patch_session_model_config.call_count == 2
    agent._cached_system_prompt = "a longer prompt after compression"
    record_harness_telemetry(agent)
    agent.session_id = "second"
    record_harness_telemetry(agent)
    assert db.patch_session_model_config.call_count == 4
    agent._persist_disabled = True
    agent.session_id = "isolated-fork"
    record_harness_telemetry(agent)
    assert db.patch_session_model_config.call_count == 4


def test_internal_memory_flush_keeps_explicit_capabilities(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "agent:\n  harness_profile: frontier_minimal\n  environment_probe: false\n")
    agent = AIAgent(
        model="gpt-6.1-sol", api_key="test-key", provider="openrouter", base_url="https://example.invalid/v1",
        enabled_toolsets=["memory"], quiet_mode=True, skip_memory=True, skip_context_files=True,
    )
    try:
        assert agent.enabled_toolsets == ["memory"]
        assert agent.valid_tool_names == {"memory"}
        assert agent._memory_store is not None
    finally:
        agent.close()


@pytest.mark.parametrize("profile", ["standard", "frontier_minimal"])
@pytest.mark.parametrize("implicit", [False, True])
def test_connected_mcp_selections_survive_repeated_refresh(profile, implicit):
    from agent.tool_snapshot import _resolve_refresh_toolsets

    agent = SimpleNamespace(
        session_id="connections", _cached_system_prompt=None, _harness_profile=profile,
        _harness_enabled_toolsets=None if implicit else ["coding"],
        _harness_toolset_config={"platform_toolsets": {"cli": ["coding"]}},
        enabled_toolsets=["frontier_minimal" if profile == "frontier_minimal" else "coding", "mcp-new"],
        disabled_toolsets=[], platform="cli",
    )
    for _ in range(2):
        enabled, _disabled = _resolve_refresh_toolsets(agent, None, None)
        assert enabled is None or "mcp-new" in enabled
        if profile == "frontier_minimal":
            assert set(enabled) == {"frontier_minimal", "mcp-new"}
            assert "read_file" not in toolsets._select_tool_names(enabled, None, True)
    # An explicit reload remains authoritative and can remove a prior connection.
    enabled, _disabled = _resolve_refresh_toolsets(agent, ["coding"], None)
    assert "mcp-new" not in enabled


@pytest.mark.parametrize("initial,target", [("standard", "frontier_minimal"), ("frontier_minimal", "standard")])
def test_reused_agent_adopts_target_session_tools_and_survives_reload(tmp_path, monkeypatch, initial, target):
    from agent.tool_snapshot import refresh_agent_mcp_tools, restore_agent_tool_prefix
    from hermes_cli.cli_session_switch import _sync_agent_to_session

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"agent:\n  harness_profile: {initial}\n  environment_probe: false\ntool_search:\n  enabled: false\n")
    db = open_persistence(profile_scope(home=tmp_path))
    target_prompt = (_MINIMAL_HARNESS_MARKER if target == "frontier_minimal" else "") + "Target prompt."
    seed_session(db, "target", "cli", system_prompt=target_prompt)
    agent = AIAgent(
        model="gpt-6.1-sol", api_key="test-key", provider="openrouter", base_url="https://example.invalid/v1",
        enabled_toolsets=["coding"], quiet_mode=True, skip_memory=True, skip_context_files=True,
        session_id="initial", session_db=db, persistence=db,
    )
    try:
        agent._cached_system_prompt = (_MINIMAL_HARNESS_MARKER if initial == "frontier_minimal" else "") + "Old prompt."
        _sync_agent_to_session(SimpleNamespace(agent=agent, conversation_history=[]), "target", parent_session_id="", reason="resume")
        assert ("read_file" in agent.valid_tool_names) == (target == "standard")
        assert agent._harness_enabled_toolsets == ["coding"]
        target_tools = list(agent.tools)
        refresh_agent_mcp_tools(agent, enabled_override=["coding"], preserve_prefix=True)
        restore_agent_tool_prefix(agent, target_tools)
        assert ("read_file" in agent.valid_tool_names) == (target == "standard")
        assert agent._resolved_harness_profile[1] == target
    finally:
        agent.close()
        db.close()
