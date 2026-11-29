"""Real reader/append boundaries for opaque retention, never trust allowances."""
from types import ModuleType, SimpleNamespace
import time

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
from tests.hermes_cli.test_code_attestation_opaque import Hostile, ledger


@pytest.mark.parametrize('entry', ['outer', 'nested', 'direct', 'prepared', 'legacy'])
def test_real_strict_reader_latches_before_any_opaque_callback(monkeypatch, entry):
    a, value = ledger(), Hostile()
    cut = {'opaque': value} if entry != 'legacy' else {}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    if entry == 'legacy':
        a._modules[('opaque', 7)] = (value, '/forged.py')
    with pytest.raises(ValueError, match='opaque_module_unattested'):
        if entry == 'nested':
            with a._lock:
                a.unknowns()
        elif entry in ('direct', 'prepared'):
            prepared = {('opaque', 7): (value, '/forged.py', None)} if entry == 'prepared' else None
            if entry == 'prepared':
                cut.clear()
            ordinary.inventory_modules(a, prepared=prepared)
        else:
            a.unknowns()
    assert a._unknown == a._blocking_unknowns == {'opaque-module:1'}
    cut.clear()
    with pytest.raises(ValueError, match='opaque_module_unattested'):
        a.unknowns()


def test_prepared_then_replacement_is_checked_again(monkeypatch):
    a = ledger()
    cut = {'x': ModuleType('x')}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    observation = ordinary.InventoryObservation(a, prepare=True)
    with observation:
        cut['x'] = Hostile()
        with pytest.raises(ValueError, match='opaque_module_unattested'):
            ordinary.inventory_modules(a, prepared=observation.prepared)
    assert not a._lock._is_owned()
    assert a._unknown == {'opaque-module:1'}


def test_full_shared_cardinality_and_repeat_no_growth(monkeypatch):
    a = ledger()
    cut = {str(n): object() for n in range(ca.MAX_UNITS)}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    result = inv.inventory_modules(a, deadline=time.monotonic() + 2)
    assert result.opaque_bindings == result.retained_opaque_bindings == ca.MAX_UNITS
    before = a._generation, a._opaque_bytes, a._opaque_next
    assert inv.inventory_modules(a, deadline=time.monotonic() + 2) == result
    assert (a._generation, a._opaque_bytes, a._opaque_next) == before
    cut.clear()
    cut['overflow'] = object()
    with pytest.raises(ValueError, match='module_inventory_limit'):
        inv.inventory_modules(a, deadline=time.monotonic() + 2)
    assert len(a._opaque_modules) == ca.MAX_UNITS
    assert a._opaque_state == 2


@pytest.mark.parametrize('boundary', ['row', 'index', 'bytes', 'serial', 'generation', 'final'])
@pytest.mark.parametrize('error', [MemoryError, KeyboardInterrupt])
def test_actual_append_publication_faults_are_sticky(monkeypatch, boundary, error):
    class FaultLedger(ca.Attestation):
        def __setattr__(self, name, value):
            if self.__dict__.get('_opaque_state') == 1 and name == self.__dict__.get('_fail_field'):
                raise error()
            object.__setattr__(self, name, value)

    class FaultDict(dict):
        def __setitem__(self, key, value):
            raise error()

    source = ledger()
    a = object.__new__(FaultLedger)
    a.__dict__.update(source.__dict__)
    if boundary in ('row', 'index'):
        original = inv._row_bytes
        def inject(name, serial, deadline):
            size = original(name, serial, deadline)
            setattr(a, '_opaque_modules' if boundary == 'row' else '_opaque_by_name', FaultDict())
            return size
        monkeypatch.setattr(inv, '_row_bytes', inject)
    elif boundary == 'final':
        def fail(*args):
            raise error()
        monkeypatch.setattr(inv, '_validate_append', fail)
    else:
        a._fail_field = {'bytes': '_opaque_bytes', 'serial': '_opaque_next', 'generation': '_generation'}[boundary]
    with pytest.raises(error):
        inv._retain_opaque(a, 'x', Hostile(), deadline=None)
    assert a._opaque_state in (1, 2)
    a._unknown, a._blocking_unknowns = set(), set()
    a._modules = {}
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.quiet_unknown_partition()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv.inventory_modules(a)


def test_no_opaque_id_audit_event(monkeypatch):
    import builtins
    a, value = ledger(), Hostile()
    original = builtins.id
    def checked(item):
        if item is value or item is Hostile:
            pytest.fail('opaque id emits an audit event')
        return original(item)
    monkeypatch.setattr(builtins, 'id', checked)
    inv.observe_opaque_bindings(a, (('x', value),), deadline=None)
    inv.observe_opaque_bindings(a, (('x', value),), deadline=None)
