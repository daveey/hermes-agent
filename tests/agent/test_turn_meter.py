"""Exact, model-visible resource-meter formatting contracts (slice 1)."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.gateway.fixtures import storage_handles as storage_fixture_helpers

from agent.turn_meter import TurnMeterSnapshot, format_turn_meter
from agent.turn_meter_integration import attach_pending_turn_meter, stage_turn_meter, turn_meter_enabled
from tests.agent.test_background_review_input_budget import _make_loop_agent, _tool_response, _final_response


close_storage_handles = storage_fixture_helpers.close_storage_handles


@pytest.fixture
def snapshot():
    return TurnMeterSnapshot(
        turn=12, context_tokens=64_200, context_window=200_000,
        input_tokens=10_000, cached_tokens=7_800, cost_usd=0.42,
        elapsed_s=145.9,
    )


def test_known_resources(snapshot):
    assert format_turn_meter(snapshot) == (
        "[meter] turn=12 ctx=64.2k/200k (32%) cached=78% cost=$0.42 elapsed=145s"
    )


@pytest.mark.parametrize("window", [None, 0, -1])
def test_unknown_or_unusable_window(snapshot, window):
    assert format_turn_meter(replace(snapshot, context_window=window)) == (
        "[meter] turn=12 ctx=64.2k cached=78% cost=$0.42 elapsed=145s"
    )


@pytest.mark.parametrize("cost", [None, float("nan"), float("inf"), -1.0])
def test_unknown_or_invalid_cost_is_not_zero(snapshot, cost):
    assert format_turn_meter(replace(snapshot, cost_usd=cost)) == (
        "[meter] turn=12 ctx=64.2k/200k (32%) cached=78% elapsed=145s"
    )


def test_known_zero_cost(snapshot):
    assert " cost=$0.00 " in format_turn_meter(replace(snapshot, cost_usd=0.0))


def test_no_input_omits_cache_even_with_stale_cached_tokens(snapshot):
    assert format_turn_meter(replace(snapshot, input_tokens=0)) == (
        "[meter] turn=12 ctx=64.2k/200k (32%) cost=$0.42 elapsed=145s"
    )


@pytest.mark.parametrize("cached,expected", [(0, 0), (-1, 0), (20_000, 100), (7_855, 79)])
def test_cache_share_rounding_and_bounds(snapshot, cached, expected):
    assert f" cached={expected}% " in format_turn_meter(replace(snapshot, cached_tokens=cached))


@pytest.mark.parametrize("tokens,expected", [(0, "0"), (999, "999"), (1000, "1k"),
                                            (1250, "1.2k"), (1999, "2k"), (1_000_000, "1000k")])
def test_compact_token_counts(tokens, expected):
    assert format_turn_meter(TurnMeterSnapshot(turn=1, context_tokens=tokens)) == (
        f"[meter] turn=1 ctx={expected} elapsed=0s"
    )


def test_context_over_window_is_not_hidden(snapshot):
    assert "ctx=64.2k/32k (201%)" in format_turn_meter(replace(snapshot, context_window=32_000))


def test_iteration_and_cost_caps(snapshot):
    assert format_turn_meter(replace(snapshot, max_iterations=50, max_cost_usd=2)) == (
        "[meter] turn=12 ctx=64.2k/200k (32%) cached=78% cost=$0.42 elapsed=145s "
        "iters_left=38 cost_cap=$2.00"
    )


@pytest.mark.parametrize("cap,left", [(12, 0), (5, 0), (0, 0), (50, 38)])
def test_iteration_budget_never_negative(snapshot, cap, left):
    assert format_turn_meter(replace(snapshot, max_iterations=cap)).endswith(f"iters_left={left}")


def test_cost_cap_does_not_invent_unknown_spend(snapshot):
    assert format_turn_meter(replace(snapshot, cost_usd=None, max_cost_usd=0)) == (
        "[meter] turn=12 ctx=64.2k/200k (32%) cached=78% elapsed=145s cost_cap=$0.00"
    )


@pytest.mark.parametrize("cap", [float("nan"), float("inf"), -1.0])
def test_invalid_cost_cap_omitted(snapshot, cap):
    assert "cost_cap=" not in format_turn_meter(replace(snapshot, max_cost_usd=cap))


@pytest.mark.parametrize("elapsed", [-1.0, float("nan"), float("inf")])
def test_invalid_elapsed_is_zero(snapshot, elapsed):
    assert format_turn_meter(replace(snapshot, elapsed_s=elapsed)).endswith("elapsed=0s")


def test_snapshot_immutable_and_formatting_repeatable(snapshot):
    before = replace(snapshot)
    first = format_turn_meter(snapshot)
    assert format_turn_meter(snapshot) == first
    assert snapshot == before
    assert "\n" not in first
    with pytest.raises(FrozenInstanceError):
        snapshot.turn = 99


@pytest.mark.parametrize("configured,override,enabled", [
    ({}, None, True), ({"turn_meter": False}, None, False),
    ({"turn_meter": False}, "1", True), ({}, "0", False),
    ({"turn_meter": False}, "invalid", False),
])
def test_config_and_environment_precedence(monkeypatch, configured, override, enabled):
    monkeypatch.delenv("HERMES_TURN_METER", raising=False)
    if override is not None:
        monkeypatch.setenv("HERMES_TURN_METER", override)
    assert turn_meter_enabled(configured) is enabled


def _meter_agent():
    return SimpleNamespace(
        _turn_meter_enabled=True, _current_api_request_id="turn:api:1",
        _turn_meter_started_at=10.0, max_iterations=50,
        context_compressor=SimpleNamespace(context_length=200_000),
        _last_turn_usage={"total_tokens": 64_200, "prompt_tokens": 60_000,
                          "cache_read_tokens": 30_000},
        session_cost_status="unknown", session_estimated_cost_usd=0.0,
    )


@pytest.mark.parametrize("content", ["tool result", [{"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}]])
def test_fresh_tail_only_and_idempotent_flush(content):
    agent = _meter_agent()
    messages = [{"role": "system", "content": "stable"}, {"role": "tool", "content": "old"}]
    prefix = deepcopy(messages)
    stage_turn_meter(agent, messages, 12)
    attach_pending_turn_meter(agent, messages)
    assert messages == prefix
    messages.append({"role": "assistant", "tool_calls": [{"id": "x"}], "content": None})
    attach_pending_turn_meter(agent, messages)
    assert "api_content" not in messages[-1]
    messages.append({"role": "tool", "content": content})
    with patch("agent.turn_meter_integration.time.monotonic", return_value=155.0):
        attach_pending_turn_meter(agent, messages)
        after = deepcopy(messages)
        stage_turn_meter(agent, messages, 12)  # replay of same completed request
        attach_pending_turn_meter(agent, messages)
    assert messages == after
    assert messages[:2] == prefix
    assert str(messages[-1]).count("[meter]") == 1
    assert "cached=50%" in str(messages[-1])
    assert "cost=" not in str(messages[-1])
    assert "elapsed=145s iters_left=38" in str(messages[-1])


@pytest.mark.parametrize("status,expected", [("actual", "cost=$0.42"), ("estimated", "cost=$0.42"), ("included", "cost=$0.00"), ("unknown", None)])
def test_final_note_uses_existing_cost_status_and_replay_sidecar(status, expected):
    agent = _meter_agent()
    agent.session_cost_status = status
    agent.session_estimated_cost_usd = 0.0 if status == "included" else 0.42
    messages = []
    stage_turn_meter(agent, messages, 1)
    messages.append({"role": "assistant", "content": "visible answer", "api_content": "existing replay"})
    attach_pending_turn_meter(agent, messages)
    assert messages[-1]["content"] == "visible answer"
    assert messages[-1]["api_content"].startswith("existing replay\n\n[meter]")
    if expected:
        assert expected in messages[-1]["api_content"]
    else:
        assert "cost=" not in messages[-1]["api_content"]


@pytest.mark.parametrize("enabled", [True, False])
def test_real_turn_loop_prefix_cache_and_retry_invariance(enabled):
    import httpx
    from openai import APIConnectionError

    agent = _make_loop_agent()
    agent._turn_meter_enabled = enabled
    agent._session_db = None
    requests = []
    responses = iter([
        _tool_response(10_000),
        APIConnectionError(request=httpx.Request("POST", "https://example.invalid")),
        _tool_response(11_000), _final_response(),
    ])

    def create(**kwargs):
        requests.append(deepcopy(kwargs))
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    agent.client.chat.completions.create.side_effect = create
    with (
        patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.turn_api_error.interruptible_backoff_sleep", return_value=None),
    ):
        result = agent.run_conversation("do some tool work")
    assert result["final_response"] == "done"
    assert len(requests) == 4
    assert requests[1]["messages"] == requests[2]["messages"]
    initial = requests[0]["messages"]
    for request in requests[1:]:
        assert request["messages"][:len(initial)] == initial
    assert agent._cached_system_prompt == "You are helpful."
    assert requests[3]["messages"][:len(requests[1]["messages"])] == requests[1]["messages"]
    for index, expected in [(0, 0), (1, 1), (2, 1), (3, 2)]:
        assert str(requests[index]["messages"]).count("[meter]") == (expected if enabled else 0)
    assert str(result["messages"]).count("[meter]") == (3 if enabled else 0)
    if enabled:
        final = result["messages"][-1]
        assert final["content"] == "done"
        assert "[meter]" in final["api_content"]


def test_usage_less_reply_does_not_reuse_cache_or_invent_cumulative_cost():
    agent = _meter_agent()
    agent.session_cost_status = "estimated"
    agent.session_estimated_cost_usd = 0.42
    messages = []
    stage_turn_meter(agent, messages, 1, response=SimpleNamespace(usage=None), context_tokens=1234)
    messages.append({"role": "assistant", "content": "done"})
    attach_pending_turn_meter(agent, messages)
    line = messages[-1]["api_content"]
    assert "ctx=1.2k/200k" in line
    assert "cached=" not in line
    assert "cost=" not in line
    agent._current_api_request_id = "turn:api:2"
    stage_turn_meter(agent, messages, 2)
    messages.append({"role": "tool", "content": "priced now"})
    attach_pending_turn_meter(agent, messages)
    assert "cost=" not in messages[-1]["content"]


def test_continuation_note_precedes_fresh_user_nudge_and_never_edits_persisted_tail():
    from agent.context_compressor import _DB_PERSISTED_MARKER

    agent = _meter_agent()
    messages = []
    stage_turn_meter(agent, messages, 1)
    messages.extend([{"role": "assistant", "content": "interim"}, {"role": "user", "content": "continue"}])
    attach_pending_turn_meter(agent, messages)
    assert "[meter]" in messages[0]["api_content"]
    assert messages[1] == {"role": "user", "content": "continue"}
    agent._current_api_request_id = "turn:api:2"
    stage_turn_meter(agent, messages, 2)
    messages.append({"role": "tool", "content": "already stored", _DB_PERSISTED_MARKER: True})
    before = deepcopy(messages)
    attach_pending_turn_meter(agent, messages)
    assert messages == before


def test_meter_is_durable_before_flush_and_repeated_flush_does_not_duplicate(tmp_path):
    from tests.agent.test_tool_call_incremental_persistence import _attach_real_session_db
    from tests.fixtures.storage_read import conversation

    agent = _make_loop_agent()
    agent._turn_meter_enabled = True
    agent._current_api_request_id = "durable:api:1"
    agent._turn_meter_started_at = 0.0
    db = _attach_real_session_db(agent, tmp_path / "state.db", "meter-durable")
    messages = [{"role": "user", "content": "question"}]
    stage_turn_meter(agent, messages, 1)
    messages.append({"role": "assistant", "content": "answer"})
    assert agent._flush_messages_to_session_db(messages) is True
    stored = conversation(db, agent.session_id)
    assert stored[-1]["content"] == "answer"
    assert stored[-1]["api_content"].startswith("answer\n\n[meter] turn=1 ")
    assert agent._flush_messages_to_session_db(messages) is True
    assert conversation(db, agent.session_id) == stored
