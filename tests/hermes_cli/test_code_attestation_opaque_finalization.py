"""Captured inventory counts must survive the actual locked finalization cut."""
import time
from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_attestation_snapshot as snapshot
from tests.hermes_cli import test_code_attestation_snapshot as helpers

ledger = helpers.ledger


def test_finalization_rejects_changed_retained_count_before_finish(ledger, monkeypatch):
    monkeypatch.setattr(ledger, '_inventory_modules_diagnostic',
                        ca.Attestation._inventory_modules_diagnostic.__get__(ledger))
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules={}))
    finished = []
    original = snapshot._Builder.finish
    def record(*args, **kwargs):
        finished.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(snapshot._Builder, 'finish', record)

    class Progress:
        def set_inventory(self, *args):
            pass

        def set_phase(self, phase):
            if phase == 'finalize':
                # Explicit internal interleaving: the reentrant lock permits
                # this callback to append after rows/result were captured.
                inv._retain_opaque(ledger, 'late', object(), deadline=None)

    with pytest.raises(ValueError, match='module_inventory_unavailable'):
        snapshot.snapshot(ledger, deadline=time.monotonic() + 2, progress=Progress())
    assert finished == []
    assert ledger._opaque_state == 0
    assert 'opaque-module:1' in ledger._blocking_unknowns
