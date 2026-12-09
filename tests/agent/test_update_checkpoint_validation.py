"""Behavioral malformed-snapshot regressions from independent cold review."""
import json
from collections import deque

import pytest

from agent.conversation_loop import _LoopState
from agent.update_checkpoint.state import capture, restore
from agent.update_checkpoint.values import decode, encode
from tools.todo_tool import TodoStore
from tests.agent.test_update_checkpoint_state import fixture


def test_compressor_route_credentials_are_never_serialized():
    original, state = fixture()
    original.context_compressor.base_url = "https://user:secret@example.com"
    with pytest.raises(ValueError):
        capture(original, state)


def test_todo_revision_and_hierarchy_survive_without_rehydrating_transcript():
    original, state = fixture()
    original._todo_store = TodoStore()
    original._todo_store.write([{"id": "parent", "content": "Original plan", "status": "in_progress"},
                                {"id": "child", "content": "Original child", "status": "pending", "parent": "parent"}])
    original._todo_store.write([{"id": "child", "status": "completed"}], merge=True)
    payload = capture(original, state)
    replacement, _ = fixture()
    replacement._todo_store = TodoStore()
    replacement._todo_store.write([{"id": "foreign", "content": "Do not keep replacement default", "status": "pending"}])
    destination = replacement._todo_store
    restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert replacement._todo_store.snapshot() == original._todo_store.snapshot()
    assert replacement._todo_store is not original._todo_store
    assert destination.read()[0]["id"] == "foreign"


@pytest.mark.parametrize("bad", [{"todos": [], "revision": True},
                                  {"todos": [{"id": "a", "content": "bad parent", "parent": "missing", "status": "pending"}], "revision": 2}])
def test_invalid_todo_snapshot_refuses_before_install(bad):
    original, state = fixture()
    original._todo_store = TodoStore()
    payload = capture(original, state)
    payload["todo"] = bad
    replacement, _ = fixture()
    replacement._todo_store = TodoStore()
    before = vars(replacement).copy()
    with pytest.raises(ValueError):
        restore(replacement, payload, _LoopState)
    assert all(vars(replacement)[key] is value for key, value in before.items())


@pytest.mark.parametrize("section,mutate", [
    ("loop", lambda loop: loop.update(current_turn_user_idx=0)),
    ("loop", lambda loop: loop["messages"][-2]["tool_calls"][0]["function"].update(arguments=[])),
    ("loop", lambda loop: loop["messages"][-1].update(content=42)),
    ("agent", lambda agent: agent.update(_cached_system_prompt=[])),
    ("guard", lambda guard: guard.update(_call_history=17)),
    ("guard", lambda guard: guard.update(_exact_failure_counts={"not-a-signature": 1})),
    ("guard", lambda guard: guard.update(_identical_streak_count=True)),
    ("guard", lambda guard: guard.update(_call_history=deque([], maxlen=1))),
])
def test_malformed_record_refuses_without_mutating_replacement(section, mutate):
    original, state = fixture()
    replacement, _ = fixture()
    payload = capture(original, state)
    value = decode(payload[section])
    mutate(value)
    payload[section] = encode(value)
    before = vars(replacement).copy()
    compressor_before = vars(replacement.context_compressor).copy()
    with pytest.raises(ValueError):
        restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert before.keys() == vars(replacement).keys()
    assert all(vars(replacement)[key] is value for key, value in before.items())
    assert vars(replacement.context_compressor) == compressor_before


def test_nonrefunded_tool_cannot_claim_zero_used_iterations():
    original, state = fixture()
    payload = capture(original, state)
    payload["budget"]["used"] = 0
    replacement, _ = fixture()
    with pytest.raises(ValueError):
        restore(replacement, payload, _LoopState)


def test_refunded_execute_code_round_retains_zero_used_iterations():
    original, state = fixture()
    state.messages[-2]["tool_calls"][0]["function"]["name"] = "execute_code"
    original.tools[0]["function"]["name"] = "execute_code"
    original.valid_tool_names = {"execute_code"}
    original.iteration_budget.refund()
    payload = capture(original, state)
    replacement, _ = fixture()
    replacement.valid_tool_names = {"execute_code"}
    restored = restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert restored.turn_id == state.turn_id
    assert replacement.iteration_budget.used == 0
