"""Actual fixed resource boundaries, not reduced-cap performance models."""
import gc
import weakref
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_attestation_snapshot as projection
from tests.hermes_cli.test_code_attestation_opaque import ledger


def test_full_mixed_capacity_and_legacy_double_charge(monkeypatch):
    a, opaque = ledger(), object()
    # Real retained legacy map at the unchanged shared limit minus one.
    a._modules = {(str(n), n): (None, None) for n in range(ca.MAX_UNITS - 2)}
    a._modules[('legacy', ca.MAX_UNITS)] = (opaque, '/forged/trusted.py')
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={}))
    result = inv.inventory_modules(a)
    assert result.retained_opaque_bindings == 1
    assert len(a._modules) + len(a._opaque_modules) == 16384
    before = a._generation, a._opaque_bytes, a._opaque_next
    assert inv.inventory_modules(a) == result
    assert before == (a._generation, a._opaque_bytes, a._opaque_next)
    with pytest.raises(ValueError, match='module_inventory_limit'):
        inv._retain_opaque(a, 'overflow', object(), deadline=None)
    assert a._opaque_state == 2
    assert len(a._modules) + len(a._opaque_modules) == 16384


def test_same_name_history_near_actual_cap_retains_all_rows():
    a = ledger()
    # Validated retained-history fixture; final append/repeat/overflow are real.
    values = [object() for _ in range(ca.MAX_UNITS - 1)]
    a._opaque_modules = {n: (value, object, 'same', n)
                         for n, value in enumerate(values, 1)}
    a._opaque_by_name = {'same': tuple(a._opaque_modules)}
    a._opaque_next = ca.MAX_UNITS
    a._opaque_bytes = sum(inv._row_bytes('same', n, None) for n in a._opaque_modules)
    a._unknown = {f'opaque-module:{n}' for n in a._opaque_modules}
    a._blocking_unknowns = set(a._unknown)
    inv._validate_opaque_state(a, deadline=None)
    last = object()
    inv._retain_opaque(a, 'same', last, deadline=None)
    assert len(a._opaque_modules) == len(a._opaque_by_name['same']) == 16384
    before = a._generation, a._opaque_bytes, a._opaque_next
    inv._retain_opaque(a, 'same', values[0], deadline=None)
    inv._retain_opaque(a, 'same', last, deadline=None)
    assert before == (a._generation, a._opaque_bytes, a._opaque_next)
    with pytest.raises(ValueError, match='module_inventory_limit'):
        inv._retain_opaque(a, 'same', object(), deadline=None)
    assert a._opaque_modules[1][0] is values[0]
    assert a._opaque_modules[16384][0] is last


def test_removed_opaque_value_and_observed_type_are_strongly_retained():
    a = ledger()
    class Value:
        pass
    value = Value()
    value_ref, type_ref = weakref.ref(value), weakref.ref(Value)
    inv.observe_opaque_bindings(a, (('gone', value),), deadline=None)
    before = a._generation, a._opaque_bytes, a._opaque_next
    del value, Value
    gc.collect()
    assert value_ref() is not None and type_ref() is not None
    inv.observe_opaque_bindings(a, (), deadline=None)
    assert before == (a._generation, a._opaque_bytes, a._opaque_next)
    assert a._opaque_modules[1][0] is value_ref()
    assert a._opaque_modules[1][1] is type_ref()
    assert a._unknown == a._blocking_unknowns == {'opaque-module:1'}


@pytest.mark.parametrize('character', ['x', '\x00', '\U0001f600'], ids=['ascii', 'nul', 'astral'])
def test_exact_encoded_row_boundary_keeps_escaping_overhead(character):
    limit = 240 * 1024
    assert inv.MAX_ENTRY_BYTES == limit
    overhead = len(inv.ENCODER.encode(inv._opaque_row('', 1)))
    width = len(inv.ENCODER.encode(character)) - 2
    count, spare = divmod(limit - overhead, width)
    name = character * count + 'x' * spare
    assert inv._row_bytes(name, 1, None) == limit + 1
    with pytest.raises(ValueError, match='entry_too_large'):
        inv._row_bytes(name + 'x', 1, None)


def test_real_audit_hook_observes_positive_id_but_no_opaque_inventory_id(tmp_path):
    from tests.hermes_cli.test_code_attestation import run_probe
    result = run_probe(tmp_path, r'''
        from hermes_cli import code_attestation_inventory as inv
        value = object()
        identities = (id(value), id(type(value)))
        events = []
        def audit(event, args):
            if event == 'builtins.id' and args[0] in identities:
                events.append(args[0])
        sys.addaudithook(audit)
        id(value)
        assert events == [identities[0]]
        events.clear()
        inv.observe_opaque_bindings(a, (('opaque', value),), deadline=None)
        inv.observe_opaque_bindings(a, (('opaque', value),), deadline=None)
        try:
            inv.observe_opaque_bindings(a, (), deadline=None, strict=True)
        except ValueError as exc:
            assert str(exc) == 'opaque_module_unattested'
        else:
            raise AssertionError('strict opaque inventory accepted')
        assert events == [], events
        print(json.dumps(True))
    ''')
    assert result is True


def test_full_snapshot_aggregate_charges_opaque_and_other_sections():
    assert projection.MAX_SNAPSHOT_BYTES == 16 * 1024 * 1024
    a = ledger()
    inv.observe_opaque_bindings(a, (('opaque', object()),), deadline=None)
    builder = projection._Builder(float('inf'))
    for row in inv.opaque_metadata_rows(a, deadline=None):
        builder.add('metadata', row)
    # Fill other sections using actual encoded entries, without changing caps.
    row = 'x' * (projection.MAX_ENTRY_BYTES - 2)
    while builder.total + projection.MAX_ENTRY_BYTES + 1 <= projection.MAX_SNAPSHOT_BYTES:
        builder.add('unknowns', row)
    remaining = projection.MAX_SNAPSHOT_BYTES - builder.total
    if remaining >= 3:
        builder.add('unknowns', 'x' * (remaining - 3))
    assert builder.total == projection.MAX_SNAPSHOT_BYTES
    with pytest.raises(ValueError, match='snapshot_too_large'):
        builder.add('quiet_blocking', 'one-more')
    assert a._unknown == a._blocking_unknowns == {'opaque-module:1'}
