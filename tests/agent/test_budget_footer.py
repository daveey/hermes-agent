"""Tests for the cache-safe runtime budget footer on tool results."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.budget_footer import (
    append_run_budget_footer,
    format_budget_footer,
    format_duration_compact,
    resolve_run_budget_seconds,
)
from agent.context_compressor import _DB_PERSISTED_MARKER
from agent.iteration_budget import IterationBudget


@pytest.mark.parametrize("seconds, expected", [
    (0, "0s"),
    (45, "45s"),
    (60, "1m"),
    (252, "4m12s"),
    (1200, "20m"),
    (3600, "1h"),
    (3900, "1h05m"),
])
def test_format_duration_compact(seconds, expected):
    assert format_duration_compact(seconds) == expected


def test_resolve_run_budget_seconds_precedence():
    assert resolve_run_budget_seconds(300.0, 600, env={"HERMES_RUN_BUDGET_SECONDS": "900"}) == 300.0
    assert resolve_run_budget_seconds(None, 600, env={"HERMES_RUN_BUDGET_SECONDS": "900"}) == 600.0
    assert resolve_run_budget_seconds(None, None, env={"HERMES_RUN_BUDGET_SECONDS": "900"}) == 900.0
    assert resolve_run_budget_seconds(None, None, env={}) is None
    assert resolve_run_budget_seconds(None, None, env={"HERMES_RUN_BUDGET_SECONDS": "0"}) is None


def test_format_budget_footer_with_and_without_card_runs():
    ib = IterationBudget(500)
    for _ in range(14):
        ib.consume()
    agent = SimpleNamespace(
        run_budget_seconds=1200.0,
        _run_budget_started_at=1000.0,
        iteration_budget=ib,
    )

    assert format_budget_footer(agent, now=1252.0, env={}) == "[budget: elapsed 4m12s / 20m | iter 14/500]"
    assert (
        format_budget_footer(
            agent,
            now=1252.0,
            env={"HERMES_CARD_RUN_COUNT": "2", "HERMES_CARD_MAX_RUNS": "8"},
        )
        == "[budget: elapsed 4m12s / 20m | iter 14/500 | run 2/8]"
    )


def test_append_run_budget_footer_gated_and_cache_safe():
    ib = IterationBudget(100)
    ib.consume()
    inactive_agent = SimpleNamespace(run_budget_seconds=None, _run_budget_started_at=None, iteration_budget=ib)
    msgs = [
        {"role": "system", "content": "static system prompt"},
        {"role": "tool", "content": "tool output"},
    ]
    assert append_run_budget_footer(inactive_agent, msgs, now=1100.0, env={}) is False
    assert msgs[1]["content"] == "tool output"

    active_agent = SimpleNamespace(run_budget_seconds=1200.0, _run_budget_started_at=1000.0, iteration_budget=ib)
    assert append_run_budget_footer(active_agent, msgs, now=1120.0, env={}) is True
    assert msgs[0]["content"] == "static system prompt"
    assert msgs[1]["content"] == "tool output\n\n[budget: elapsed 2m / 20m | iter 1/100]"

    # Idempotent on same unpersisted message
    assert append_run_budget_footer(active_agent, msgs, now=1130.0, env={}) is False
    assert msgs[1]["content"].count("[budget: ") == 1


def test_append_run_budget_footer_skips_persisted_and_handles_multimodal():
    active_agent = SimpleNamespace(run_budget_seconds=600.0, _run_budget_started_at=1000.0)
    persisted_msgs = [{"role": "tool", "content": "old", _DB_PERSISTED_MARKER: True}]
    assert append_run_budget_footer(active_agent, persisted_msgs, now=1060.0, env={}) is False
    assert persisted_msgs[0]["content"] == "old"

    mm_msgs = [{"role": "tool", "content": [{"type": "text", "text": "screenshot"}]}]
    assert append_run_budget_footer(active_agent, mm_msgs, now=1060.0, env={}) is True
    assert mm_msgs[0]["content"][-1] == {"type": "text", "text": "[budget: elapsed 1m / 10m]"}
    assert append_run_budget_footer(active_agent, mm_msgs, now=1065.0, env={}) is False


def test_append_run_budget_footer_does_not_cross_assistant_boundary():
    active_agent = SimpleNamespace(run_budget_seconds=600.0, _run_budget_started_at=1000.0)
    msgs = [
        {"role": "tool", "content": "prior turn tool output"},
        {"role": "assistant", "content": "prior assistant reply"},
        {"role": "user", "content": "follow-up user message"},
    ]
    assert append_run_budget_footer(active_agent, msgs, now=1120.0, env={}) is False
    assert msgs[0]["content"] == "prior turn tool output"


def test_append_run_budget_footer_no_duplicate_after_long_wrapup_notice():
    active_agent = SimpleNamespace(run_budget_seconds=600.0, _run_budget_started_at=1000.0)
    msgs = [{"role": "tool", "content": "tool output"}]
    assert append_run_budget_footer(active_agent, msgs, now=1120.0, env={}) is True
    # Simulate a 350+ char wrap-up or iteration-budget notice appended after the footer
    msgs[0]["content"] += "\n\n" + ("[SYSTEM NOTICE — wrap up] " * 16)
    assert len(msgs[0]["content"]) > 400
    assert append_run_budget_footer(active_agent, msgs, now=1180.0, env={}) is False
    assert msgs[0]["content"].count("[budget: ") == 1
