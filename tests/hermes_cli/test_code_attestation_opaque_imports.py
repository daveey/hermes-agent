"""Cold sibling imports must compose before an attestation ledger exists."""
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize('first,second', [
    ('hermes_cli.code_attestation_inventory', 'hermes_cli.code_attestation_snapshot'),
    ('hermes_cli.code_attestation_snapshot', 'hermes_cli.code_attestation_inventory'),
])
def test_cold_inventory_snapshot_import_orders(first, second):
    # This is cycle compatibility, not audited core custody or live boot proof.
    result = subprocess.run(
        [sys.executable, '-I', '-c',
         'import sys, importlib; sys.path.insert(0, "."); '
         'importlib.import_module(sys.argv[1]); importlib.import_module(sys.argv[2]); '
         'print("cold-import-ok")', first, second],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'cold-import-ok'


def test_actual_cold_diagnostics_import_and_observer_ignore_opaque_logging():
    result = subprocess.run(
        [sys.executable, '-I', '-c', textwrap.dedent('''
            import sys, threading
            sys.path.insert(0, '.')
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('logging attribute callback: ' + name)
            sys.modules['logging'] = Opaque()
            assert 'hermes_cli.code_inventory_diagnostics' not in sys.modules
            from hermes_cli import code_inventory_diagnostics as ordinary
            assert ordinary.logger is None and calls == []
            from hermes_cli import code_attestation as ca
            a = object.__new__(ca.Attestation)
            a._lock = threading.RLock()
            a._modules = {}
            a._unknown, a._blocking_unknowns = set(), set()
            a._generation = 0
            a._settle = lambda **kw: None
            ordinary.initialize_opaque_state(a)
            # A stale sink must not enable optional observer timing either.
            ordinary.logger = Opaque()
            for enabled in (False, True):
                for nested in (False, True):
                    if nested:
                        a._lock.acquire()
                    try:
                        try:
                            with ordinary.InventoryObservation(a, enabled=enabled) as timing:
                                assert timing is None
                                assert a._lock._is_owned()
                                raise LookupError('body')
                        except LookupError:
                            pass
                        else:
                            raise AssertionError('body exception swallowed')
                        assert a._lock._is_owned() is nested
                    finally:
                        if nested:
                            a._lock.release()
            # Real outer preparation still executes strict verification.
            try:
                with ordinary.InventoryObservation(a, prepare=True):
                    raise AssertionError('opaque logging accepted')
            except ValueError as exc:
                assert str(exc) == 'opaque_module_unattested', str(exc)
            assert 'opaque-module:1' in a._blocking_unknowns
            assert calls == []
            assert not a._lock._is_owned()
            print('opaque-logging-ok')
        ''')],
        cwd=Path(__file__).resolve().parents[2], capture_output=True,
        text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'opaque-logging-ok'
