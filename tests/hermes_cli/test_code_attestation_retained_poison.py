"""Malformed retained observations cannot become a clean cached observation."""
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
from tests.hermes_cli.test_code_attestation_opaque import ledger


class Nonexact(str):
    pass


@pytest.mark.parametrize('retained', [
    [], {('legacy', 1): (object(), Nonexact('/fake.py'))},
    {'legacy': (object(), None)}, {('legacy',): (object(), None)},
    {(Nonexact('legacy'), 1): (object(), None)},
    {('legacy', False): (object(), None)},
    {('legacy', 1): [object(), None]}, {('legacy', 1): (object(),)},
])
@pytest.mark.parametrize('reader', ['direct', 'diagnostic', 'strict'])
@pytest.mark.parametrize('report_fails', [False, True])
def test_invalid_retained_cut_poison_is_sticky(monkeypatch, retained, reader, report_fails):
    a = ledger()
    a._modules = retained
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={}))
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    if report_fails:
        def failed_report(reason):
            raise MemoryError('no reason allocation')
        a.mark_unknown = failed_report
    with pytest.raises(ValueError):
        if reader == 'direct':
            inv._retained_modules(a, deadline=None)
        elif reader == 'diagnostic':
            inv.inventory_modules(a)
        else:
            a.integrity_observation()
    assert a._modules is retained  # never repair or discard historical evidence
    assert a._opaque_state == 2
    if report_fails:
        assert not a._unknown and not a._blocking_unknowns
    for read in (a.latched_unknowns, a.quiet_unknown_partition,
                 a.integrity_observation, lambda: inv.inventory_modules(a)):
        with pytest.raises(ValueError, match='opaque_state_unavailable'):
            read()


def test_retained_scan_mutation_is_sticky(monkeypatch):
    a = ledger()
    a._modules = {('first', 1): (None, None)}

    def mutate_during_scan(deadline):
        a._modules[('second', 2)] = (None, None)

    monkeypatch.setattr(ca, '_check_inventory_deadline', mutate_during_scan)
    with pytest.raises(ValueError, match='module_metadata_unavailable'):
        inv._retained_modules(a, deadline=None)
    assert a._opaque_state == 2
    assert len(a._modules) == 2
    with pytest.raises(ValueError, match='opaque_state_unavailable'):
        a.latched_unknowns()


def test_valid_retained_cut_remains_readable(monkeypatch):
    a = ledger()
    a._modules = {('sentinel', 1): (None, None)}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={}))
    assert inv._retained_modules(a, deadline=None) == a._modules
    assert inv.inventory_modules(a).retained_opaque_bindings == 0
    assert a._opaque_state == 0
    assert a.latched_unknowns() == ()
    assert a.quiet_unknown_partition() == ([], [])
