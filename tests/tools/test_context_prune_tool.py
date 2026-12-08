"""Model-facing index/weight inspection and validated range editing."""

from copy import deepcopy
import json

import pytest

from agent.context_self_prune import ContextSelfPruner
from tools.context_prune_tool import context_prune_tool
from tools.registry import registry


@pytest.fixture
def history():
    return [
        {"role": "system", "content": "fixed instructions"},
        {"role": "developer", "content": "fixed policy"},
        {"role": "user", "content": "initial task"},
        {"role": "assistant", "content": "old answer " * 100},
        {"role": "user", "content": "old subtask"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "old", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "old", "content": "large stale result " * 1000},
        {"role": "assistant", "content": "completed"},
        {"role": "user", "content": "current task"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "now", "type": "function", "function": {"name": "context_prune", "arguments": "{}"}},
        ]},
    ]


def call(history, action, ranges=None, pruner=None):
    return json.loads(context_prune_tool(
        action, ranges, messages=history, pruner=pruner or ContextSelfPruner(), current_turn_start=8,
    ))


def test_inspect_is_compact_weighted_and_read_only(history):
    before = deepcopy(history)
    result = call(history, "inspect")
    assert result["items_total"] == len(history)
    assert [row["idx"] for row in result["items"]] == list(range(len(history)))
    assert all(len(row["preview"]) <= 80 for row in result["items"])
    assert result["items"][6]["tool_name"] == "read_file"
    assert result["items"][6]["est_tokens"] > result["items"][7]["est_tokens"]
    assert {r["idx"] for r in result["items"] if r["protected"]} == {0, 1, 2, 8, 9}
    assert "large stale result " * 10 not in json.dumps(result)
    assert history == before


def test_prune_uses_original_indices_and_reports_effect(history):
    original = deepcopy(history)
    pruner = ContextSelfPruner()
    result = call(history, "prune", [{"start": 5, "end": 7}, {"start": 3, "end": 5, "summary": "done"}], pruner)
    assert result["items_before"] == len(original)
    assert result["items_after"] == len(history)
    assert result["tokens_after_est"] < result["tokens_before_est"]
    assert history[3] == {"role": "assistant", "content": "[harness] Context pruned: done"}
    assert history[-2:] == original[-2:]
    assert pruner.last_good == original
    assert pruner.self_prune_pending


@pytest.mark.parametrize("ranges", [
    None, [], {}, [None], [{"start": 3}], [{"start": True, "end": 4}],
    [{"start": 3, "end": "4"}], [{"start": -1, "end": 4}],
    [{"start": 3, "end": 4, "summary": 42}], [{"start": 3, "end": 4, "summary": "x" * 1001}],
    [{"start": 3, "end": 4, "extra": True}], [{"start": 3, "end": 4}] * 65,
    [{"start": 3, "end": 4}, {"start": 3, "end": 5}],
    [{"start": 0, "end": 1}], [{"start": 1, "end": 2}], [{"start": 2, "end": 3}],
    [{"start": 8, "end": 9}], [{"start": 9, "end": 10}], [{"start": 3, "end": 100}],
    [{"start": 5, "end": 6}], [{"start": 6, "end": 7}],
])
def test_bad_or_protected_edits_are_atomic(history, ranges):
    before = deepcopy(history)
    result = call(history, "prune", ranges)
    assert "error" in result
    assert history == before


def test_requires_live_agent_and_rejects_unknown_action(history):
    assert "error" in json.loads(context_prune_tool("inspect"))
    assert "error" in json.loads(registry.dispatch("context_prune", {"action": "inspect"}))
    assert "error" in call(history, "unknown")


def test_pending_transaction_refuses_second_edit_but_allows_inspect(history):
    pruner = ContextSelfPruner()
    call(history, "prune", [{"start": 3, "end": 5}], pruner)
    before = deepcopy(history)
    # Explicit current boundary changed with the first edit.
    assert "error" in json.loads(context_prune_tool(
        "prune", [{"start": 3, "end": 5}], messages=history, pruner=pruner, current_turn_start=6,
    ))
    assert "items" in json.loads(context_prune_tool("inspect", messages=history, pruner=pruner, current_turn_start=6))
    assert history == before

@pytest.mark.parametrize("selection", [[], ["terminal"], ["session_search"]])
def test_platform_selection_does_not_silently_add_context_prune(selection):
    from tools.toolsets import _get_platform_tools
    assert "context_prune" not in _get_platform_tools({"platform_toolsets": {"cli": selection}}, "cli")


def test_platform_can_select_and_disable_context_prune():
    from tools.toolsets import _get_platform_tools
    selected = {"platform_toolsets": {"cli": ["context_prune"]}}
    assert _get_platform_tools(selected, "cli") == {"context_prune"}
    selected["agent"] = {"disabled_toolsets": ["context_prune"]}
    assert _get_platform_tools(selected, "cli") == set()


def test_tool_is_discoverable_in_named_and_default_core_toolsets():
    from tools.schemas import get_tool_definitions
    for toolsets in (["context_prune"], ["hermes-cli"]):
        definitions = get_tool_definitions(toolsets, quiet_mode=True, skip_tool_search_assembly=True)
        assert any(item["function"]["name"] == "context_prune" for item in definitions)
