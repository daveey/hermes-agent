"""Tests for split/dieted KANBAN_GUIDANCE and headless worker toolset pruning."""
from __future__ import annotations

import pytest

from agent.prompt_builder import (
    KANBAN_GUIDANCE,
    KANBAN_ORCHESTRATOR_GUIDANCE,
    build_kanban_guidance,
)
from tools.toolsets import (
    KANBAN_WORKER_DISABLED_TOOLSETS,
    _select_tool_names,
    session_disabled_toolsets,
)


def test_kanban_guidance_omits_orchestrator_and_boosters():
    assert "## Orchestrator" not in KANBAN_GUIDANCE
    assert "kanban_create" not in KANBAN_GUIDANCE
    assert "MUST" not in KANBAN_GUIDANCE
    assert "NEVER" not in KANBAN_GUIDANCE
    # Core factual invariants preserved
    for token in ("$HERMES_KANBAN_WORKSPACE", "kanban_heartbeat", "kanban_ask_human", "kanban_wait", "clarify"):
        assert token in KANBAN_GUIDANCE


@pytest.mark.parametrize("role", ["builder", "worker", "BUILDER", "Worker"])
def test_builder_worker_never_gets_orchestrator_guidance(role):
    tools = {"kanban_show", "kanban_complete", "kanban_create", "kanban_depend_on"}
    result = build_kanban_guidance(tools, worker_role=role)
    assert result == KANBAN_GUIDANCE
    assert KANBAN_ORCHESTRATOR_GUIDANCE not in result


def test_orchestrator_guidance_requires_kanban_create_tool():
    without_create = build_kanban_guidance({"kanban_show", "kanban_complete"}, worker_role="promoter")
    assert without_create == KANBAN_GUIDANCE

    with_create = build_kanban_guidance(
        {"kanban_show", "kanban_complete", "kanban_create"}, worker_role="promoter"
    )
    assert KANBAN_GUIDANCE in with_create
    assert KANBAN_ORCHESTRATOR_GUIDANCE in with_create

    with_create_env_builder = build_kanban_guidance(
        {"kanban_show", "kanban_create"}, env={"HERMES_WORKER_ROLE": "builder"}
    )
    assert with_create_env_builder == KANBAN_GUIDANCE


def test_headless_kanban_worker_prunes_gui_and_clarify_toolsets():
    disabled = session_disabled_toolsets(None, "desktop", oneshot=False, kanban_worker=True)
    for ts in KANBAN_WORKER_DISABLED_TOOLSETS:
        assert ts in disabled

    selected = _select_tool_names(enabled_toolsets=None, disabled_toolsets=disabled, quiet_mode=True)
    for dropped in (
        "clarify",
        "desktop_preview",
        "drive_preview",
        "annotate_preview",
        "gui_tour",
        "show_tip",
        "set_theme",
        "setup_beat",
        "desktop_project",
    ):
        assert dropped not in selected
    assert "kanban_show" in selected
    assert "report_harness_problem" in selected
