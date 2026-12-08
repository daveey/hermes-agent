"""Harness profiles alter stock coaching, not trusted inputs or runtime permissions."""
from types import SimpleNamespace

import pytest

from agent import system_prompt as sp
from tests.agent.test_system_prompt import _make_agent


@pytest.mark.parametrize("model", [
    "openai/gpt-5.4", "gpt-5.2-codex", "gpt-6.1-sol", "gpt-6.2-astra-pro",
    "anthropic/claude-opus-4.8", "claude-sonnet-4-6-20260217",
    "claude-fable-5-2", "claude-mythos-5-2", "o3", "o4",
    "google/gemini-2.5-pro", "gemini-3-pro-preview",
    "us.anthropic.claude-opus-4-6-v1:0", "claude-opus-4@20250514",
])
def test_auto_frontier(model):
    assert sp.resolve_harness_profile("auto", model) == "frontier_minimal"


@pytest.mark.parametrize("model", [
    None, "", "custom-llm", "gpt-4.1", "gpt-5-mini", "gpt-5.4-nano",
    "gpt-6-luna", "gpt-5.3-codex-fast", "gpt-5.3-codex-spark",
    "openai/gpt-5-mini:free", "gpt-5.4-nano-20261201", "claude-haiku-4-5",
    "gemini-3-flash", "gemini-2.5-pro-lite", "vendor/my-gpt-6-sol",
    "gpt-50x", "claude-opus-3", "class:fast", "qwen3-8b",
])
def test_auto_fast_and_unknown(model):
    assert sp.resolve_harness_profile("auto", model) == "standard"


@pytest.mark.parametrize("setting", [None, True, False, 7, [], {}, "typo", "AUTO"])
def test_invalid_setting_is_standard(setting):
    assert sp.resolve_harness_profile(setting, "gpt-6.1-sol") == "standard"


@pytest.mark.parametrize("profile", ["standard", "frontier_minimal"])
@pytest.mark.parametrize("model", ["gpt-6.1-sol", "gpt-5-mini", None])
def test_explicit_profile_wins(profile, model):
    assert sp.resolve_harness_profile(profile, model) == profile


@pytest.mark.parametrize("tools", [[], ["terminal"], [
    "terminal", "skill_view", "skills_list", "skill_manage", "memory", "session_search",
]])
def test_base_budget_and_descriptive_capabilities(tools):
    prompt = sp.build_frontier_minimal_prompt(_make_agent(valid_tool_names=tools))
    assert 0 < len(prompt.split()) <= 500
    assert ("The skills index" in prompt) == ("skill_view" in tools)
    assert ("Session search retrieves" in prompt) == ("session_search" in tools)
    assert ("Enabled memory stores" in prompt) == ("memory" in tools)
    assert "MUST" not in prompt


@pytest.fixture
def quiet_prompt(monkeypatch):
    """Remove unrelated host probes; context/skill readers remain real."""
    monkeypatch.setattr(sp, "_coding_parts", lambda _: (["OLD CODING COACHING"], [], []))
    monkeypatch.setattr(sp, "_post_workspace_parts", lambda _: [])
    monkeypatch.setattr(sp._pb, "build_environment_hints", lambda: "")
    monkeypatch.setattr(sp, "_frozen_plugin_prompt_sections", lambda _: ())
    monkeypatch.setattr(sp, "_active_profile_line", lambda _: "")
    monkeypatch.setattr(sp, "_timestamp_line", lambda _: "")
    monkeypatch.delenv("HERMES_IGNORE_RULES", raising=False)


def test_minimal_assembly_replaces_coaching_and_preserves_inputs(tmp_path, monkeypatch, quiet_prompt):
    home = tmp_path / "home"
    skills = home / "skills" / "pinned-domain"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "---\nname: pinned-domain\ndescription: Domain knowledge\n---\nPINNED DOMAIN CONTENT\n")
    (home / "config.yaml").write_text("skills:\n  auto_load: [pinned-domain]\n")
    (home / "SOUL.md").write_text("USER AUTHORED PERSONA")
    workspace = tmp_path / "project"
    workspace.mkdir()
    # Deliberately larger than the base budget: trusted context is not capped at 500 words.
    context = "PROJECT GUIDANCE " + "trusted " * 600
    (workspace / "AGENTS.md").write_text(context)
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))
    agent = _make_agent(
        _harness_profile="frontier_minimal", _session_db=SimpleNamespace(db_path=home / "state.db"), platform="cli",
        valid_tool_names={"terminal", "skills_list", "skill_view", "skill_manage"},
        model="gpt-6.1-sol", _tool_use_enforcement=True, _execution_guidance=True,
        _task_completion_guidance=True, _parallel_tool_call_guidance=True,
    )
    parts = sp.build_system_prompt_parts(agent, "CALLER INSTRUCTIONS")
    assert "USER AUTHORED PERSONA" in parts["stable"]
    assert "PINNED DOMAIN CONTENT" in parts["stable"]
    assert context.strip() in parts["context"]
    assert "CALLER INSTRUCTIONS" in parts["context"]
    assert "pinned-domain" in parts["volatile"]
    assert "OLD CODING COACHING" not in parts["stable"]
    assert sp.TOOL_USE_ENFORCEMENT_GUIDANCE not in parts["stable"]
    assert sp.TASK_COMPLETION_GUIDANCE not in parts["stable"]
    assert sp.PARALLEL_TOOL_CALL_GUIDANCE not in parts["stable"]


def test_default_and_standard_identical_and_minimal_base_budget(quiet_prompt, monkeypatch):
    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *a, **kw: "")
    monkeypatch.setattr(sp._pb, "build_context_files_prompt", lambda **kw: "")
    default = sp.build_system_prompt_parts(_make_agent())
    standard = sp.build_system_prompt_parts(_make_agent(_harness_profile="standard"))
    minimal = sp.build_system_prompt_parts(_make_agent(_harness_profile="frontier_minimal"))
    assert default == standard
    assert "OLD CODING COACHING" in standard["stable"]
    assert len(minimal["stable"].split()) <= 500
    assert minimal["stable"] == sp._MINIMAL_HARNESS_MARKER + sp.build_frontier_minimal_prompt(_make_agent())


def test_selection_frozen_until_session_reset(quiet_prompt, monkeypatch):
    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *a, **kw: "")
    monkeypatch.setattr(sp._pb, "build_context_files_prompt", lambda **kw: "")
    agent = _make_agent(_harness_profile="auto", model="gpt-6.1-sol")
    first = sp.build_system_prompt(agent)
    agent.model = "gpt-5-mini"
    agent._harness_profile = "standard"
    assert sp.build_system_prompt(agent) == first
    sp.invalidate_system_prompt(agent)
    assert sp.build_system_prompt(agent) == first
    agent._session_reset_epoch = 1
    sp.invalidate_system_prompt(agent)
    assert sp.build_system_prompt(agent) != first
    assert "OLD CODING COACHING" in sp.build_system_prompt(agent)


@pytest.mark.parametrize("reconstruct", [False, True])
@pytest.mark.parametrize("original, changed", [
    ("frontier_minimal", "standard"), ("standard", "frontier_minimal"),
])
def test_profile_survives_fresh_agent_restore_and_compression(original, changed, reconstruct, quiet_prompt, monkeypatch):
    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *a, **kw: "")
    monkeypatch.setattr(sp._pb, "build_context_files_prompt", lambda **kw: "")
    first = _make_agent(_harness_profile=original, model="gpt-6.1-sol")
    stored = sp.build_system_prompt(first)
    restored = _make_agent(_harness_profile=changed, model="gpt-5-mini",
                           _cached_system_prompt=stored, _use_prompt_caching=True)
    if reconstruct:
        sp.reconstruct_static_prefix(restored)
        assert restored._cached_system_prompt_static == first._cached_system_prompt_static
    sp.invalidate_system_prompt(restored)
    assert sp._harness_profile(restored) == original
    assert sp.build_system_prompt(restored) == stored


@pytest.mark.parametrize("resolved_before_switch", [False, True])
@pytest.mark.parametrize("reconstruct", [False, True])
@pytest.mark.parametrize("target_profile, current_profile", [
    ("frontier_minimal", "standard"), ("standard", "frontier_minimal"),
])
def test_existing_session_switch_adopts_target_profile(
    target_profile, current_profile, reconstruct, resolved_before_switch, quiet_prompt, monkeypatch,
):
    from hermes_cli.cli_session_switch import _sync_agent_to_session
    from run_agent import AIAgent

    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *a, **kw: "")
    monkeypatch.setattr(sp._pb, "build_context_files_prompt", lambda **kw: "")
    target = _make_agent(_harness_profile=target_profile)
    target_prompt = sp.build_system_prompt(target)
    # Both the old cached bytes and the old selection must be discarded; neither
    # the current config nor the previous conversation owns the target's profile.
    agent = _make_agent(_harness_profile=current_profile, session_id="old",
                        _transition_context_engine_session=lambda **kw: None,
                        _use_prompt_caching=True)
    agent._cached_system_prompt = sp.build_system_prompt(agent)
    if not resolved_before_switch:
        # A restored old prompt may not have assembled a static prefix yet.
        del agent._resolved_harness_profile
    agent._session_db = SimpleNamespace(get_session=lambda sid: {
        "system_prompt": target_prompt if sid == "target" else None,
    })
    agent.reset_session_state = lambda: AIAgent.reset_session_state(agent)
    agent._invalidate_system_prompt = lambda: sp.invalidate_system_prompt(agent)
    cli = SimpleNamespace(agent=agent, conversation_history=[])
    _sync_agent_to_session(cli, "target", parent_session_id="", reason="resume")
    if reconstruct:
        agent._cached_system_prompt = target_prompt
        sp.reconstruct_static_prefix(agent)
        assert agent._cached_system_prompt_static == target._cached_system_prompt_static
    sp.invalidate_system_prompt(agent)
    assert sp.build_system_prompt(agent) == target_prompt
    # A subsequent /new has no persisted prompt: select today's configuration,
    # never the previous session's cached bytes or frozen selection.
    agent._cached_system_prompt = target_prompt
    agent.session_id = "new"
    agent.reset_session_state()
    agent._invalidate_system_prompt()
    assert sp._harness_profile(agent) == current_profile
    assert sp.build_system_prompt(agent) != target_prompt


def test_tool_enabled_stock_base_budget(quiet_prompt, monkeypatch):
    monkeypatch.setattr(sp._pb, "load_soul_md", lambda *a, **kw: "")
    monkeypatch.setattr(sp._pb, "build_context_files_prompt", lambda **kw: "")
    monkeypatch.setattr(sp, "_skills_prompt", lambda _: "")
    monkeypatch.setattr(sp, "_auto_load_parts", lambda _: [])
    agent = _make_agent(_harness_profile="frontier_minimal", model="gpt-6.1-sol",
                        valid_tool_names={"terminal", "skill_view", "memory", "session_search"},
                        _task_completion_guidance=True, _parallel_tool_call_guidance=True,
                        _tool_use_enforcement=True, _execution_guidance=True)
    stable = sp.build_system_prompt_parts(agent)["stable"]
    # Even including the live steering contract, stock base is below the cap.
    assert len(stable.split()) <= 500
    assert sp.STEER_CHANNEL_NOTE in stable
    assert sp.TOOL_USE_ENFORCEMENT_GUIDANCE not in stable
    assert "OLD CODING COACHING" not in stable


def test_minimal_preserves_worker_and_steer_contracts():
    agent = _make_agent(_harness_profile="frontier_minimal", valid_tool_names={"terminal"},
                        _kanban_worker_guidance="WORKER LIFECYCLE")
    parts = sp._guidance_parts(agent)
    assert "WORKER LIFECYCLE" in parts
    assert sp.STEER_CHANNEL_NOTE in parts
    agent.platform = "cron"
    assert sp.STEER_CHANNEL_NOTE not in sp._guidance_parts(agent)


@pytest.mark.parametrize("profile", ["standard", "frontier_minimal", "auto"])
def test_config_loader_reaches_prompt_selection(tmp_path, monkeypatch, profile):
    from agent.agent_init import _apply_agent_section
    from hermes_cli.config import load_config

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        f"agent:\n  harness_profile: {profile}\n  environment_probe: false\n")
    config = load_config()
    agent = SimpleNamespace(run_budget_seconds=None, model="gpt-6.1-sol")
    _apply_agent_section(agent, config)
    assert agent._harness_profile == profile
    assert sp._harness_profile(agent) == ("standard" if profile == "standard" else "frontier_minimal")
