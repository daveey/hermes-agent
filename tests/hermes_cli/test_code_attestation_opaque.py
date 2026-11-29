"""Opaque diagnostic observations never become execution provenance."""
import threading
from types import ModuleType

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary


def ledger():
    a = object.__new__(ca.Attestation)
    a._lock = threading.RLock()
    a._modules, a._opaque_modules, a._opaque_by_name = {}, {}, {}
    a._opaque_state, a._opaque_bytes, a._opaque_next = 0, 0, 1
    a._generation = 0
    a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
    a._settle = lambda **kw: None
    a._module_file = lambda *args, **kw: None
    return a


class Hostile:
    def __getattribute__(self, name):
        pytest.fail('opaque attribute callback')

    def __eq__(self, other):
        pytest.fail('opaque equality callback')

    def __hash__(self):
        raise AssertionError('opaque hash callback')

    def __bool__(self):
        pytest.fail('opaque bool callback')

    def __repr__(self):
        pytest.fail('opaque repr callback')


def test_opaque_completed_cut_is_explicit_sticky_and_repeat_stable(monkeypatch):
    a, value = ledger(), Hostile()
    cut = {'opaque': value, 'normal': ModuleType('normal'), 'none': None}
    a._module_snapshot = lambda: tuple(cut.items())
    monkeypatch.setattr(inv, 'sys', type('System', (), {'modules': cut}), raising=False)
    result = inv.inventory_modules(a)
    assert (result.snapshot_entries, result.normal_modules, result.none_sentinels,
            result.opaque_bindings, result.retained_opaque_bindings) == (3, 1, 1, 1, 1)
    assert a._unknown == a._blocking_unknowns == {'opaque-module:1'}
    assert all(item[0] is not value for item in a._modules.values())
    generation = a._generation
    assert inv.inventory_modules(a) == result
    assert a._generation == generation
    cut.pop('opaque')
    assert inv.inventory_modules(a).retained_opaque_bindings == 1
    with pytest.raises(ValueError, match='opaque_module_unattested'):
        inv.observe_opaque_bindings(a, tuple(cut.items()), deadline=None, strict=True)


@pytest.mark.parametrize('state', [None, False, True, '0', 1, 2, -1])
def test_cached_reader_refuses_malformed_or_poisoned_state(state):
    a = ledger()
    a._opaque_state = state
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.quiet_unknown_partition()


def test_cached_reader_refuses_missing_state():
    a = ledger()
    del a._opaque_state
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('nested', [False, True])
def test_observer_never_constructs_optional_logging(monkeypatch, enabled, nested):
    a = ledger()
    monkeypatch.setattr(ordinary, 'InventoryDiagnostics', lambda: pytest.fail('optional logging constructed'))
    if nested:
        a._lock.acquire()
    try:
        with pytest.raises(LookupError, match='body'):
            with ordinary.InventoryObservation(a, enabled=enabled) as diagnostic:
                assert diagnostic is None
                assert a._lock._is_owned()
                raise LookupError('body')
        assert a._lock._is_owned() is nested
    finally:
        if nested:
            a._lock.release()


@pytest.mark.parametrize('field,bad', [
    ('_opaque_modules', []), ('_opaque_by_name', []),
    ('_opaque_next', False), ('_opaque_next', 0), ('_opaque_next', 3),
    ('_opaque_bytes', False), ('_opaque_bytes', -1), ('_opaque_bytes', 1),
])
def test_corrupt_empty_sidecar_is_sticky_even_without_raw_reason(field, bad):
    a = ledger()
    setattr(a, field, bad)
    a.mark_unknown = lambda reason: (_ for _ in ()).throw(MemoryError())
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert a._opaque_state == 2
    a._unknown.clear()
    a._blocking_unknowns.clear()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()


@pytest.mark.parametrize('which', ['blocking', 'raw'])
@pytest.mark.parametrize('exception', [MemoryError, KeyboardInterrupt])
def test_actual_unknown_set_fault_leaves_unreadable_state(which, exception):
    class FailingSet(set):
        def add(self, value):
            raise exception()
    a = ledger()
    setattr(a, '_blocking_unknowns' if which == 'blocking' else '_unknown', FailingSet())
    with pytest.raises(exception):
        inv._retain_opaque(a, 'opaque', Hostile(), deadline=None)
    assert a._opaque_state in (1, 2)
    a._unknown, a._blocking_unknowns = set(), set()
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()


def test_alias_replacement_removal_and_class_change_are_retained():
    class A:
        pass
    class B:
        pass
    a, value = ledger(), A()
    inv.observe_opaque_bindings(a, (('x', value), ('alias', value)), deadline=None)
    assert len(a._opaque_modules) == 2
    value.__class__ = B
    inv.observe_opaque_bindings(a, (('x', value),), deadline=None)
    inv.observe_opaque_bindings(a, (('x', Hostile()),), deadline=None)
    inv.observe_opaque_bindings(a, (), deadline=None)
    assert len(a._opaque_modules) == 4
    assert a._unknown == a._blocking_unknowns == {f'opaque-module:{i}' for i in range(1, 5)}
    assert a._opaque_modules[1][1] is A
    assert a._opaque_modules[3][1] is B


def test_forged_legacy_filename_is_not_evidence_and_is_double_charged(monkeypatch):
    a, value = ledger(), Hostile()
    a._modules[('old', 1)] = (value, '/trusted/forged.py')
    inv.observe_opaque_bindings(a, (), deadline=None)
    assert len(a._modules) == len(a._opaque_modules) == 1
    assert a._unknown == {'opaque-module:1'}
    monkeypatch.setattr(ca, 'MAX_UNITS', 2)
    with pytest.raises(ValueError):
        inv._retain_opaque(a, 'new', Hostile(), deadline=None)
    assert a._opaque_state == 2


def test_opaque_metaclass_and_dead_weak_proxy_need_no_callbacks():
    import weakref
    class Meta(type):
        def __getattribute__(cls, name):
            pytest.fail('metaclass attribute')
        def __hash__(cls):
            raise AssertionError('metaclass hash')
        def __eq__(cls, other):
            pytest.fail('metaclass equality')
    class Value(Hostile, metaclass=Meta):
        pass
    a, value = ledger(), Value()
    referent = Hostile()
    proxy = weakref.proxy(referent)
    inv.observe_opaque_bindings(a, (('meta', value), ('proxy', proxy)), deadline=None)
    del referent
    generation = a._generation
    inv.observe_opaque_bindings(a, (('meta', value), ('proxy', proxy)), deadline=None)
    assert a._generation == generation
    assert len(a._opaque_modules) == 2
