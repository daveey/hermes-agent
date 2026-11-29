"""Independent resource/shape seams, not allocator-exhaustion witnesses."""
from types import ModuleType, SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
from tests.hermes_cli.test_code_attestation_opaque import ledger


@pytest.mark.parametrize('index,owned', [({'x': (1, 1)}, {1: None}), ({'x': (2,)}, {1: None})])
def test_index_rejects_count_and_foreign_member_independently(index, owned):
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validated_name_index(index, owned, None)


@pytest.mark.parametrize('serial', [True, 1.0])
def test_empty_history_next_requires_exact_int(serial):
    a = ledger()
    a._opaque_next = serial
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)


@pytest.mark.parametrize('size', [-1, inv.MAX_SNAPSHOT_BYTES + 1])
def test_byte_bound_refuses_before_index_work(monkeypatch, size):
    a = ledger()
    a._opaque_bytes = size
    reached = []
    original = inv._validated_name_index
    def record(*args):
        reached.append(True)
        return original(*args)
    monkeypatch.setattr(inv, '_validated_name_index', record)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert reached == []


def test_combined_capacity_refuses_before_retained_traversal(monkeypatch):
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    a._modules = dict.fromkeys(range(ca.MAX_UNITS))
    reached = []
    original = inv._row_bytes
    def record(*args):
        reached.append(True)
        return original(*args)
    monkeypatch.setattr(inv, '_row_bytes', record)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert reached == []


@pytest.mark.parametrize('key,number', [(True, 1), (1.0, 1), (0, 0)])
def test_retained_key_type_and_range_are_not_masked_by_number(key, number):
    a = ledger()
    value = object()
    a._opaque_modules = {key: (value, type(value), 'x', number)}
    a._opaque_by_name = {'x': (number,)}
    a._opaque_next = 2
    a._opaque_bytes = inv._row_bytes('x', key, None)
    reason = f'opaque-module:{key}'
    a._unknown = {reason}
    a._blocking_unknowns = {reason}
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)


def test_aggregate_rows_refuse_before_index_materialization(monkeypatch):
    a = ledger()
    inv._retain_opaque(a, 'x', object(), deadline=None)
    # Defensive encoder seam: oversized accumulated row bytes cannot proceed
    # into index materialization, even when the final stored-size check refuses.
    monkeypatch.setattr(inv, '_row_bytes', lambda *args: inv.MAX_SNAPSHOT_BYTES + 1)
    reached = []
    original = inv._validated_name_index
    def record(*args):
        reached.append(True)
        return original(*args)
    monkeypatch.setattr(inv, '_validated_name_index', record)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert reached == []


def test_none_and_normal_counts_are_distinct(monkeypatch):
    a = ledger()
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={'a': None}))
    result = inv.inventory_modules(a)
    assert (result.none_sentinels, result.normal_modules) == (1, 0)


def test_normal_append_at_shared_limit_never_writes_extra_row(monkeypatch):
    a = ledger()
    a._modules = {(str(i), id(None)): (None, None) for i in range(ca.MAX_UNITS)}
    original = dict(a._modules)
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={'extra': ModuleType('extra')}))
    with pytest.raises(ValueError):
        inv.inventory_modules(a)
    assert a._modules == original
    assert 'module-inventory-limit' in a._blocking_unknowns


def test_same_type_replacement_is_new_observation():
    a = ledger()
    first, second = object(), object()
    inv._retain_opaque(a, 'x', first, deadline=None)
    inv._retain_opaque(a, 'x', second, deadline=None)
    assert len(a._opaque_modules) == 2
    assert a._opaque_modules[1][0] is first
    assert a._opaque_modules[2][0] is second
    assert a._unknown == {'opaque-module:1', 'opaque-module:2'}


@pytest.mark.parametrize('count', [0, ca.MAX_UNITS, ca.MAX_UNITS + 1])
def test_legacy_snapshot_retains_its_exact_bound(monkeypatch, count):
    a = ledger()
    monkeypatch.setattr(ordinary, 'sys', SimpleNamespace(modules=dict.fromkeys(range(count))))
    result = ordinary.module_snapshot(a)
    assert len(result) == min(count, ca.MAX_UNITS)
    assert ('module-inventory-limit' in a._unknown) is (count > ca.MAX_UNITS)


def test_cold_helper_resolves_off_lock_and_reuses_cached_under_lock(monkeypatch):
    a = ledger()
    monkeypatch.setattr(ordinary, '_inventory_helper', None)
    assert ordinary._resolve_inventory_helper(a) is inv
    with a._lock:
        assert ordinary._resolve_inventory_helper(a) is inv


@pytest.mark.parametrize('lock', [SimpleNamespace(), SimpleNamespace(_is_owned=False),
                                 SimpleNamespace(_is_owned=lambda: True)])
def test_cold_helper_refuses_unknown_or_owned_lock(monkeypatch, lock):
    monkeypatch.setattr(ordinary, '_inventory_helper', None)
    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        ordinary._resolve_inventory_helper(SimpleNamespace(_lock=lock))
    assert ordinary._inventory_helper is None


@pytest.mark.parametrize('enabled,held', [(False, False), (False, True), (True, False), (True, True)])
def test_only_enabled_outer_observer_resolves_helper(monkeypatch, enabled, held):
    a = ledger()
    calls = []
    monkeypatch.setattr(ordinary, '_resolve_inventory_helper',
                        lambda value, *, deadline=None: calls.append(value))
    if held:
        a._lock.acquire()
    try:
        observer = ordinary.InventoryObservation(a, enabled=enabled)
        assert observer.diagnostics is None
        assert calls == ([a] if enabled and not held else [])
    finally:
        if held:
            a._lock.release()


class TupleSubclass(tuple):
    pass


class DictSubclass(dict):
    pass


class StrSubclass(str):
    pass


@pytest.mark.parametrize('prepared', [
    DictSubclass(),
    {TupleSubclass(('x', 1)): (None, None, None)},
    {('x', 1, 2): (None, None, None)},
    {(StrSubclass('x'), 1): (None, None, None)},
    {('x', True): (None, None, None)},
    {('x', 1): TupleSubclass((None, None, None))},
    {('x', 1): (None, None, None, None)},
])
def test_prepared_shape_rejects_before_history_is_observed(prepared):
    calls = []
    helper = SimpleNamespace(diagnostic_module_cut=lambda *args, **kw: (),
                             observe_opaque_bindings=lambda *args, **kw: calls.append(args[1]))
    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        ordinary._strict_cut(ledger(), helper, None, prepared)
    assert calls == [()]


def test_valid_prepared_history_control():
    calls = []
    helper = SimpleNamespace(diagnostic_module_cut=lambda *args, **kw: (),
                             observe_opaque_bindings=lambda *args, **kw: calls.append(args[1]))
    assert ordinary._strict_cut(ledger(), helper, None, {('x', 1): (None, None, None)}) == ()
    assert calls == [(), [('x', None)]]
