import json

import pytest

from agent.conversation_loop import _LoopState
from agent.update_checkpoint.state import capture, restore
from agent.update_checkpoint.values import decode, encode
from tests.agent.test_update_checkpoint_state import fixture
from agent.update_checkpoint.state import AGENT_FIELDS
from agent.update_checkpoint.runtime_values import VALIDATORS


@pytest.mark.parametrize(
    'section,field,invalid',
    [
        ('loop', 'original_user_message', 42),
        ('agent', 'max_tokens', []),
        ('agent', '_turn_meter_request_id', {}),
        ('compressor', 'context_length', False),
    ],
)
def test_invalid_value_refuses_before_install(section, field, invalid):
    original, state = fixture()
    original.max_tokens = 2048
    replacement, _ = fixture()
    replacement.context_compressor.context_length = 4000
    before = vars(replacement).copy()
    payload = capture(original, state)
    decoded = decode(payload[section])
    decoded[field] = invalid
    payload[section] = encode(decoded)
    with pytest.raises(ValueError):
        restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert vars(replacement) == before
    assert replacement.context_compressor.context_length == 4000


@pytest.mark.parametrize('field', ['_current_turn_id', '_cached_system_prompt'])
def test_missing_required_runtime_value_refuses(field):
    original, state = fixture()
    original._current_turn_id = state.turn_id
    replacement, _ = fixture()
    replacement._current_turn_id = 'replacement-turn'
    replacement._cached_system_prompt = 'replacement prompt'
    before = vars(replacement).copy()
    payload = capture(original, state)
    saved = decode(payload["agent"])
    del saved[field]
    payload["agent"] = encode(saved)
    with pytest.raises(ValueError):
        restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert vars(replacement) == before


def test_oversized_encoded_guard_history_refuses():
    original, state = fixture()
    replacement, _ = fixture()
    before = vars(replacement).copy()
    payload = capture(original, state)
    guard = dict(payload["guard"][1])
    _, entries, limit = guard["_call_history"]
    entries[:] = entries * (limit + 1)
    with pytest.raises(ValueError):
        restore(replacement, json.loads(json.dumps(payload)), _LoopState)
    assert vars(replacement) == before


def test_closed_runtime_schema_covers_every_saved_cell():
    assert set(VALIDATORS) == set(AGENT_FIELDS)


@pytest.mark.parametrize("field", ["_plugin_user_context", "_ext_prefetch_cache", "final_response", "_pending_verification_response"])
@pytest.mark.parametrize("value", [42, {}, [], True])
def test_optional_loop_text_never_installs_malformed_runtime(field, value):
    source, state = fixture()
    target, _ = fixture()
    before = vars(target).copy()
    payload = capture(source, state)
    record = decode(payload["loop"])
    record[field] = value
    payload["loop"] = encode(record)
    with pytest.raises(ValueError, match="invalid optional loop text"):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is item for key, item in before.items())


@pytest.mark.parametrize("wire", [["dict", ""], ["dict", {}], ["dict", [[1]]], ["dict", ["ab"]],
                                  ["list", "", None], ["tuple", {}, None], ["set", "", None],
                                  ["frozenset", {}, None], ["ToolCallSignature", []]])
def test_tagged_container_requires_canonical_wire_body(wire):
    with pytest.raises(ValueError):
        decode(wire)


def test_separate_budget_cell_cannot_expand_saved_iteration_limit():
    source, state = fixture()
    target, _ = fixture()
    before = vars(target).copy()
    payload = capture(source, state)
    payload["budget"]["max_total"] = 999
    with pytest.raises(ValueError, match="inconsistent saved iteration budget"):
        restore(target, payload, _LoopState)
    assert all(vars(target)[key] is item for key, item in before.items())


@pytest.mark.parametrize("field", AGENT_FIELDS)
def test_no_saved_runtime_cell_may_inherit_replacement_default(field):
    original, state = fixture()
    replacement, _ = fixture()
    before = vars(replacement).copy()
    payload = capture(original, state)
    saved = decode(payload["agent"])
    del saved[field]
    payload["agent"] = encode(saved)
    with pytest.raises(ValueError, match="incomplete saved runtime"):
        restore(replacement, payload, _LoopState)
    assert all(vars(replacement)[key] is value for key, value in before.items())


@pytest.mark.parametrize("field", AGENT_FIELDS)
def test_every_saved_runtime_cell_has_a_type_guard(field):
    original, state = fixture()
    replacement, _ = fixture()
    before = vars(replacement).copy()
    payload = capture(original, state)
    saved = decode(payload["agent"])
    # The value codec supports tuples in guard/file evidence, but no runtime
    # cell admits this tuple in place of its expected type.
    saved[field] = ("invalid-runtime-type",)
    payload["agent"] = encode(saved)
    with pytest.raises(ValueError, match="invalid saved runtime"):
        restore(replacement, payload, _LoopState)
    assert all(vars(replacement)[key] is value for key, value in before.items())


@pytest.mark.parametrize("limit,entries", [(0, [1]), (1, [1, 2]), (False, []), (-1, []), (1, "not-list")])
def test_deque_decode_refuses_loss_or_malformed_bounds(limit, entries):
    with pytest.raises(ValueError):
        decode(["deque", entries, limit])


@pytest.mark.parametrize("field", ["user_message", "original_user_message"])
@pytest.mark.parametrize("value", [42, [], {}, True])
def test_both_request_representations_require_content(field, value):
    original, state = fixture()
    payload = capture(original, state)
    loop = decode(payload["loop"])
    loop[field] = value
    payload["loop"] = encode(loop)
    with pytest.raises(ValueError, match="invalid original request content"):
        restore(fixture()[0], payload, _LoopState)
