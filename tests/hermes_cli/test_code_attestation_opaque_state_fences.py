"""Independent early-fence contracts; downstream refusals must not mask them."""
import time
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_attestation_snapshot as snapshot
from tests.hermes_cli import test_code_attestation_snapshot as helpers
from tests.hermes_cli.test_code_attestation_opaque import ledger as empty_ledger

ledger = helpers.ledger


def test_refused_constructor_initializes_state_before_return(tmp_path, monkeypatch):
    def refuse(*args):
        raise ca._Refuse('unsupported-route')
    monkeypatch.setattr(ca, '_detect_route', refuse)
    a = ca.Attestation(tmp_path, 'a' * 40, _install_key=ca._INSTALL_KEY)
    assert a._refused is True
    assert type(a._opaque_state) is int and a._opaque_state == 0
    assert a._opaque_modules == a._opaque_by_name == {}
    assert a._opaque_next == 1 and a._opaque_bytes == 0
    assert 'unsupported-route' in a._unknown


@pytest.mark.parametrize('state', [1, 2])
def test_after_fork_preserves_poison_and_retained_history(state):
    a = empty_ledger()
    value = object()
    inv._retain_opaque(a, 'x', value, deadline=None)
    rows, index = a._opaque_modules, a._opaque_by_name
    a._opaque_state = state
    # Execute the actual child-reset callback, not an OS fork in pytest.
    a._after_fork()
    assert a._opaque_state == state
    assert a._opaque_modules is rows and a._opaque_by_name is index
    assert rows[1][0] is value
    assert 'fork-inherited-attestation' in a._unknown
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()


@pytest.mark.parametrize('reader', ['partition', 'unknowns', 'integrity'])
def test_nested_fresh_reader_refuses_before_settlement(reader, monkeypatch):
    a = empty_ledger()
    settled = []
    monkeypatch.setattr(a, '_settle', lambda **kw: settled.append(True))
    from hermes_cli import code_inventory_diagnostics as ordinary
    ordinary._resolve_inventory_helper(a)
    a._opaque_state = 1
    # Real nested observer with a warm helper: no cold-import refusal or outer
    # preparation may mask the early reader's no-settlement contract.
    with a._lock:
        with pytest.raises(ValueError, match='opaque_state_unavailable'):
            if reader == 'partition':
                a.quiet_unknown_partition(inventory=True)
            elif reader == 'unknowns':
                a.unknowns()
            else:
                a.integrity_observation()
    assert settled == []


def test_poisoned_diagnostic_cut_never_traverses_namespace(monkeypatch):
    a = empty_ledger()
    a._opaque_state = 1
    touched = []
    class System:
        @property
        def modules(self):
            touched.append(True)
            return {}
    monkeypatch.setattr(inv, 'sys', System())
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv.diagnostic_module_cut(a, deadline=None)
    assert touched == []


def test_supported_custom_mro_must_start_with_observed_type():
    class Meta(type):
        def mro(cls):
            return [object, cls]

    observed = Meta('Observed', (), {})
    value = observed()
    mro = type.__dict__['__mro__'].__get__(observed)
    assert type(value) is observed
    assert type(mro) is tuple and mro[0] is object
    a = empty_ledger()
    a._opaque_modules = {1: (value, observed, 'x', 1)}
    a._opaque_by_name = {'x': (1,)}
    a._opaque_next = 2
    a._opaque_bytes = inv._row_bytes('x', 1, None)
    a._unknown = {'opaque-module:1'}
    a._blocking_unknowns = {'opaque-module:1'}
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._validate_opaque_state(a, deadline=None)
    assert a._opaque_state == 2


def test_validated_append_cannot_reset_existing_poison():
    a = empty_ledger()
    a._opaque_state = 2
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        inv._retain_opaque(a, 'x', object(), deadline=None, validated=True)
    assert a._opaque_state == 2
    assert not a._opaque_modules


@pytest.mark.parametrize('phase', ['inventory', 'projection', 'finalize'])
def test_snapshot_rechecks_poison_before_next_phase(ledger, monkeypatch, phase):
    monkeypatch.setattr(ledger, '_inventory_modules_diagnostic',
                        ca.Attestation._inventory_modules_diagnostic.__get__(ledger))
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={}))
    entered = []
    target, name = {
        'inventory': (ledger, '_inventory_modules_diagnostic'),
        'projection': (inv, 'opaque_metadata_rows'),
        'finalize': (snapshot._Builder, 'finish'),
    }[phase]
    original = getattr(target, name)
    def record(*args, **kwargs):
        entered.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(target, name, record)

    class Progress:
        def set_inventory(self, *args):
            pass

        def set_phase(self, current):
            if current == phase:
                # Explicit reentrant instrumentation seam, not a claim that
                # an independent thread bypasses the held ledger lock.
                ledger._opaque_state = 1

    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        snapshot.snapshot(ledger, deadline=time.monotonic() + 2, progress=Progress())
    assert entered == []
    assert ledger._opaque_state == 1
    assert not ledger._lock._is_owned()
