"""Explicit initialization for legacy hand-built ledgers, never production defaults."""
import threading
from types import SimpleNamespace

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary


def initialize(ledger):
    ledger._opaque_modules, ledger._opaque_by_name = {}, {}
    ledger._opaque_state, ledger._opaque_bytes, ledger._opaque_next = 0, 0, 1
    if not hasattr(ledger, '_lock'):
        ledger._lock = threading.RLock()
    if not hasattr(ledger, '_unknown'):
        ledger._unknown = set()
    if not hasattr(ledger, '_blocking_unknowns'):
        ledger._blocking_unknowns = set()
    if not hasattr(ledger, '_check_opaque_state'):
        ledger._check_opaque_state = ca.Attestation._check_opaque_state.__get__(ledger)
    if not hasattr(ledger, 'mark_unknown'):
        ledger.mark_unknown = ca.Attestation.mark_unknown.__get__(ledger)
    return ledger


def snapshot_source(monkeypatch, ledger):
    """Adapt an existing test's mutable reference-cut producer at the sys seam."""
    source = SimpleNamespace(modules={})
    original = inv.diagnostic_module_cut
    def cut(ledger, *, deadline):
        source.modules = dict(ledger._module_snapshot())
        return original(ledger, deadline=deadline)
    monkeypatch.setattr(inv, 'sys', source)
    monkeypatch.setattr(inv, 'diagnostic_module_cut', cut)
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)


def empty_result():
    return inv.ModuleInventoryResult(0, 0, 0, 0, 0)
