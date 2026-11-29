"""Unmasked preflight contracts; malformed seams are not allocator witnesses."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from tests.hermes_cli.test_code_attestation_opaque import ledger


def test_scope_rejects_equal_string_subclass():
    class Scope(str):
        pass
    result = replace(inv.ModuleInventoryResult(0, 0, 0, 0, 0),
                     scope=Scope('bounded_reference_cut_and_retained_history'))
    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        inv.validate_inventory_result(result)


@pytest.mark.parametrize('state,appending', [(False, False), (True, True), (0.0, False)])
def test_state_exact_type_is_not_masked_by_value(state, appending):
    a = ledger()
    a._opaque_state = state
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None, appending=appending)


@pytest.mark.parametrize('field', ['_opaque_modules', '_opaque_by_name'])
def test_retention_containers_reject_otherwise_valid_dict_subclasses(field):
    class Mapping(dict):
        pass
    a = ledger()
    setattr(a, field, Mapping())
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert a._opaque_state == 2


def test_index_cardinality_refuses_before_record_traversal(monkeypatch):
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    a._opaque_by_name['y'] = (1,)
    traversed = []
    original = inv._row_bytes
    def record(*args):
        traversed.append(True)
        return original(*args)
    monkeypatch.setattr(inv, '_row_bytes', record)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert traversed == []


def test_live_cut_rejects_dict_subclass_without_global_sys_mutation(monkeypatch):
    class Mapping(dict):
        pass
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=Mapping()))
    a = ledger()
    with pytest.raises(ValueError, match='module_metadata_unavailable'):
        inv.diagnostic_module_cut(a, deadline=None)
    assert a._opaque_state == 2


def test_live_cut_limit_refuses_before_names_and_returns_no_subset(monkeypatch):
    # Use actual cap, not a reduced production bound. Spy only on later work.
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={str(i): None for i in range(ca.MAX_UNITS + 1)}))
    names = []
    monkeypatch.setattr(inv, '_name_preflight', lambda *args: names.append(args[0]))
    a = ledger()
    with pytest.raises(ValueError, match='module_inventory_limit'):
        inv.diagnostic_module_cut(a, deadline=None)
    assert names == []
    assert 'module-inventory-limit' in a._blocking_unknowns
    assert a._opaque_state == 2


@pytest.mark.parametrize('bucket,owned', [([1], {1: None}), ((), {}),
                                        ((1,) * (ca.MAX_UNITS + 1), dict.fromkeys(range(ca.MAX_UNITS + 1)))])
def test_bucket_contract_without_later_equality_mask(bucket, owned):
    # Direct validated-index seam: later checked/expected equality must not
    # hide bucket type/empty/bound clauses; owned covers every tested member.
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validated_name_index({'x': bucket}, owned, None)


def test_append_next_exact_type_with_equal_numeric_value():
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    a._opaque_state, a._opaque_next = 1, 2.0
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_append(a, 'x', 1, a._opaque_modules[1], a._opaque_by_name['x'], None)


@pytest.mark.parametrize('helper', ['_name_preflight', '_row_bytes'])
def test_string_and_row_preflight_spend_original_deadline(helper):
    args = ('x', -1.0) if helper == '_name_preflight' else ('x', 1, -1.0)
    with pytest.raises(TimeoutError, match='snapshot_deadline'):
        getattr(inv, helper)(*args)


def test_aggregate_preflight_precedes_raw_writes(monkeypatch):
    a = ledger()
    # Defensive internal seam, not a claim of reachable settled byte mismatch.
    # Isolate the append's resource guard from final validation.
    a._opaque_bytes = inv.MAX_SNAPSHOT_BYTES
    calls = []
    original = a.mark_unknown
    def record(reason):
        calls.append(reason)
        original(reason)
    monkeypatch.setattr(a, 'mark_unknown', record)
    with pytest.raises(ValueError):
        inv._retain_opaque(a, 'x', object(), deadline=None, validated=True)
    assert not any(reason.startswith('opaque-module:') for reason in calls)
    assert a._opaque_modules == {}
    assert a._opaque_state != 0


def test_direct_append_final_full_validation_catches_history_damage(monkeypatch):
    a = ledger()
    original = inv._validate_append
    def damage_after_delta(*args):
        original(*args)
        a._opaque_bytes += 1
    monkeypatch.setattr(inv, '_validate_append', damage_after_delta)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._retain_opaque(a, 'x', object(), deadline=None)
    assert a._opaque_state != 0
    assert 'opaque-module:1' in a._unknown


def test_valid_index_and_finite_deadline_controls():
    assert inv._validated_name_index({'x': (1,)}, {1: None}, None) == {'x': (1,)}
    inv._name_preflight('x', float('inf'))
    assert inv._row_bytes('x', 1, float('inf')) > 0
