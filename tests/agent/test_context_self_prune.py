"""Behavioral contract for transactional, model-directed context pruning."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent.context_self_prune import ContextSelfPruner, PruneRange, is_history_rejection


@pytest.fixture
def history():
    return [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "initial task"},
        {"role": "assistant", "content": "old explanation"},
        {"role": "user", "content": "old subtask"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "terminal", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "b", "content": "old output b"},
        {"role": "tool", "tool_call_id": "a", "content": [{"type": "text", "text": "old output a"}]},
        {"role": "assistant", "content": "subtask finished"},
        {"role": "user", "content": "active task"},
    ]


class ProviderError(Exception):
    def __init__(self, status_code, message="invalid message history"):
        super().__init__(message)
        self.status_code = status_code


def test_batch_uses_original_half_open_indices_and_promotes_only_after_success(history):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7), PruneRange(2, 4, "old work")], current_turn_start=8)
    assert history == before[:2] + [{"role": "assistant", "content": "[harness] Context pruned: old work"}] + before[7:]
    assert pruner.last_good == before
    assert pruner.self_prune_pending
    seen = []
    assert pruner.call_provider(history, lambda messages: seen.append(deepcopy(messages)) or "accepted") == "accepted"
    assert seen == [history]
    assert pruner.last_good == history
    assert not pruner.self_prune_pending
    assert not pruner.rollback(history, ProviderError(400))


def test_snapshot_is_deeply_isolated_from_input_and_public_getter(history):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(2, 4)], current_turn_start=8)
    history[2]["tool_calls"][0]["function"]["arguments"] = "changed"
    exposed = pruner.last_good
    exposed[6]["content"][0]["text"] = "changed"
    assert pruner.last_good == before
    assert pruner.rollback(history, ProviderError(422))
    assert history[:8] == before[:8]
    assert history[8]["content"].startswith("active task\n\n[harness]")
    history[6]["content"][0]["text"] = "mutated after rollback"
    assert pruner.last_good == before


@pytest.mark.parametrize("ranges", [
    [PruneRange(4, 5)], [PruneRange(5, 7)], [PruneRange(4, 6)],
    [PruneRange(5, 6)], [PruneRange(2, 5)],
])
def test_orphan_boundaries_are_rejected_without_any_mutation(history, ranges):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    with pytest.raises(ValueError, match="orphan"):
        pruner.prune(history, ranges, current_turn_start=8)
    assert history == before
    assert pruner.last_good is None
    assert not pruner.self_prune_pending


@pytest.mark.parametrize("ranges", [
    [PruneRange(0, 1)], [PruneRange(1, 2)], [PruneRange(8, 9)],
    [PruneRange(7, 10)], [PruneRange(2, 4), PruneRange(3, 4)],
])
def test_protected_and_overlapping_ranges_are_atomic(history, ranges):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    with pytest.raises(ValueError):
        pruner.prune(history, ranges, current_turn_start=8)
    assert history == before
    assert not pruner.self_prune_pending


@pytest.mark.parametrize("args", [(True, 3), (1, 1), (-1, 2), (2, 1), (1.0, 3), (1, "3"), (1, 3, 42)])
def test_range_input_validation(args):
    with pytest.raises(ValueError):
        PruneRange(*args)


@pytest.mark.parametrize("error", [
    ProviderError(400), ProviderError(422),
    ValueError("Stream validation: unpaired tool call a"),
    ValueError("tool_result block has no matching tool_use block"),
    ValueError("No tool output found for function call call_a"),
    ValueError("tool_calls must be followed by tool messages"),
])
def test_provider_rejection_automatically_restores_and_retries_once(history, error):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    attempts = []

    def request(messages):
        attempts.append(deepcopy(messages))
        if len(attempts) == 1:
            raise error
        return "accepted"

    assert pruner.call_provider(history, request) == "accepted"
    assert len(attempts) == 2
    assert len(attempts[0]) < len(before)
    assert attempts[1][:8] == before[:8]
    assert "[harness] Context prune rolled back" in attempts[1][8]["content"]
    assert str(error) in attempts[1][8]["content"]
    assert not pruner.self_prune_pending
    assert history == attempts[1]


def test_stream_failure_after_partial_delivery_rolls_back(history):
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    attempts = []

    def stream(messages):
        attempts.append(deepcopy(messages))
        yield "partial"
        if len(attempts) == 1:
            raise ValueError("unpaired tool output from stream validator")
        yield "complete"

    assert pruner.call_provider(history, lambda messages: list(stream(messages))) == ["partial", "complete"]
    assert len(attempts) == 2
    assert history[:8] == before[:8]
    assert not pruner.self_prune_pending


def test_retry_failure_propagates_and_does_not_get_another_retry(history):
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    attempts = []
    error = ProviderError(400)

    def reject(messages):
        attempts.append(deepcopy(messages))
        raise error

    with pytest.raises(ProviderError) as caught:
        pruner.call_provider(history, reject)
    assert caught.value is error
    assert len(attempts) == 2
    assert not pruner.self_prune_pending
    with pytest.raises(ProviderError):
        pruner.call_provider(history, reject)
    assert len(attempts) == 3


@pytest.mark.parametrize("error", [ProviderError(429), ProviderError(500), TimeoutError("timed out"),
                                      ValueError("malformed JSON stream"), ValueError("missing content")])
def test_unrelated_failure_preserves_pending_edit_without_retry(history, error):
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    edited = deepcopy(history)
    attempts = []

    def reject(messages):
        attempts.append(messages)
        raise error

    with pytest.raises(type(error)) as caught:
        pruner.call_provider(history, reject)
    assert caught.value is error
    assert len(attempts) == 1
    assert history == edited
    assert pruner.self_prune_pending
    pruner.call_provider(history, lambda messages: "later success")
    assert not pruner.self_prune_pending
    assert pruner.last_good == edited


def test_no_pending_edit_never_rolls_back_or_retries(history):
    pruner = ContextSelfPruner()
    attempts = []

    def reject(messages):
        attempts.append(messages)
        raise ProviderError(422)

    with pytest.raises(ProviderError):
        pruner.call_provider(history, reject)
    assert len(attempts) == 1
    assert pruner.last_good is None


def test_empty_batch_and_second_pending_prune(history):
    pruner = ContextSelfPruner()
    pruner.prune(history, [], current_turn_start=8)
    assert pruner.last_good is None
    assert not pruner.self_prune_pending
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    checkpoint = pruner.last_good
    with pytest.raises(ValueError, match="pending"):
        pruner.prune(history, [PruneRange(2, 4)], current_turn_start=5)
    assert pruner.last_good == checkpoint


def test_inflight_tool_call_is_allowed_but_not_pruned(history):
    history.append({"role": "assistant", "content": None, "tool_calls": [{"id": "active"}]})
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    assert history[-1]["tool_calls"] == [{"id": "active"}]


@pytest.mark.parametrize("error", [ProviderError(400), ProviderError(422), ValueError("unpaired tool call in stream")])
def test_rollback_keeps_tool_results_appended_after_prune_exactly_once(history, error):
    history.append({"role": "assistant", "content": None, "tool_calls": [
        {"id": "prune"}, {"id": "sibling"},
    ]})
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    results = [
        {"role": "tool", "tool_call_id": "sibling", "content": "effect already executed"},
        {"role": "tool", "tool_call_id": "prune", "content": "pruned"},
    ]
    history.extend(deepcopy(results))
    attempts = []

    def request(messages):
        attempts.append(deepcopy(messages))
        if len(attempts) == 1:
            raise error
        assert messages[:8] == before[:8]
        assert messages[9:] == before[9:] + results
        return "accepted"

    assert pruner.call_provider(history, request) == "accepted"
    assert len(attempts) == 2
    assert history[-2:] == results
    assert pruner.last_good == before
    assert not pruner.self_prune_pending


def test_multimodal_active_user_and_bounded_rollback_note(history):
    content = [{"type": "text", "text": "active task"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
    history[-1]["content"] = deepcopy(content)
    pruner = ContextSelfPruner()
    pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    assert pruner.rollback(history, ProviderError(400, "x" * 10000))
    assert history[-1]["content"][:2] == content
    assert len(history[-1]["content"][2]["text"]) < 400
    assert not pruner.rollback(history, ProviderError(400))


def test_response_status_code_classification():
    error = Exception("invalid request")
    error.response = SimpleNamespace(status_code=422)
    assert is_history_rejection(error)


@pytest.mark.parametrize("change", ["missing", "duplicate", "unknown", "missing_id"])
def test_malformed_completed_round_cannot_be_pruned(history, change):
    if change == "missing":
        history[6] = {"role": "assistant", "content": "interrupted round"}
    elif change == "duplicate":
        history[6]["tool_call_id"] = "b"
    elif change == "unknown":
        history[5]["tool_call_id"] = "unknown"
    else:
        history[4]["tool_calls"][0].pop("id")
    before = deepcopy(history)
    pruner = ContextSelfPruner()
    with pytest.raises(ValueError):
        pruner.prune(history, [PruneRange(4, 7)], current_turn_start=8)
    assert history == before
    assert pruner.last_good is None
