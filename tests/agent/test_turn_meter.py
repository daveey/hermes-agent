"""Exact, model-visible resource-meter formatting contracts (slice 1)."""

from dataclasses import FrozenInstanceError, replace

import pytest

from agent.turn_meter import TurnMeterSnapshot, format_turn_meter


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
