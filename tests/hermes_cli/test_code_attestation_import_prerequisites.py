"""Cold provenance imports must reject opaque prerequisites before callbacks.

Process-local real Attestation readers; not a live bootstrap or allocator proof.
"""
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


# Each prerequisite is reached by the selected real import, not merely by a
# synthetic preflight helper. Remove only its importing sibling to make it cold.
CASES = [
    ('strict', 'hermes_cli.code_attestation_inventory', ''),
    ('diagnostic', 'hermes_cli.code_attestation_inventory', ''),
    ('public', 'hermes_cli.code_attestation_snapshot', ''),
    ('snapshot', 'hermes_cli.code_attestation_inventory', ''),
    ('direct', 'hermes_cli.code_attestation', ''),
    ('warm_snapshot', 'hermes_cli.plugin_review_records', ''),
    ('strict', 'hermes_cli.code_attestation', ''),
    ('diagnostic', 'hermes_cli.code_attestation', ''),
    ('strict', 'hermes_cli.code_attestation_snapshot', ''),
    ('diagnostic', 'hermes_cli.code_attestation_snapshot', ''),
    ('public', 'hermes_cli.plugin_review_records', ''),
    ('public', 'hermes_cli.code_provenance_disk', ''),
    ('strict', 'dataclasses', ''),
    ('public', 'json', ''),
    ('public', '__future__', ''),
    ('strict', 'copy', 'dataclasses'),
    ('strict', 'inspect', 'dataclasses'),
    ('strict', 'tokenize', 'dataclasses,inspect'),
    ('public', 'json.decoder', 'json'),
    ('public', 'json.scanner', 'json,json.decoder'),
    ('public', '_json', 'json,json.decoder,json.scanner,json.encoder'),
    ('strict', '_io', ''),
    ('diagnostic', '_io', ''),
    ('public', '_io', ''),
]


@pytest.mark.parametrize('entry,target,cold', CASES)
@pytest.mark.parametrize('reason_fails', [False, True])
def test_opaque_import_prerequisite_is_sticky_before_callback(entry, target, cold, reason_fails, tmp_path):
    result = subprocess.run(
        [sys.executable, '-I', '-c', textwrap.dedent('''
            import sys, threading, time
            from pathlib import Path
            sys.path.insert(0, '.')
            import hermes_cli
            from hermes_cli import code_attestation as ca
            from hermes_cli import code_inventory_diagnostics as ordinary
            entry, target, cold, reason_fails, root = sys.argv[1:]
            snapshot = None
            if entry in ('snapshot', 'warm_snapshot'):
                from hermes_cli.code_attestation_snapshot import snapshot
            if entry in ('direct', 'warm_snapshot'):
                from hermes_cli import code_attestation_inventory as inventory
            if entry == 'warm_snapshot':
                from hermes_cli import code_attestation_snapshot as snapshot_module
                snapshot_module.disk_identity = lambda *args: {}
                # Preserve actual inventory/retention; avoid unrelated filesystem
                # classification while reaching the later registry import.
                inventory.diagnostic_module_cut = lambda *args, **kw: ()
            a = object.__new__(ca.Attestation)
            a._lock = threading.RLock()
            a._modules = {}
            a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
            a._generation = 0
            a._settle = lambda **kw: None
            a.core_root = Path(root)
            ordinary.initialize_opaque_state(a)
            if entry == 'warm_snapshot':
                a._reviewed_plugins = {'test': {}}
            ca._installed = a
            ordinary._inventory_helper = None
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('opaque prerequisite callback: ' + name)
            def fail_reason(*args):
                raise MemoryError('reason allocation')
            if reason_fails == 'True':
                a.mark_unknown = fail_reason
            removals = [] if entry in ('direct', 'warm_snapshot') else ['hermes_cli.code_attestation_inventory']
            if entry not in ('snapshot', 'direct', 'warm_snapshot'):
                removals.append('hermes_cli.code_attestation_snapshot')
            removals.extend(filter(None, cold.split(',')))
            saved_modules = sys.modules.copy()
            saved_attrs = []
            for name in removals + [target]:
                parent, _, attr = name.rpartition('.')
                package = sys.modules.get(parent)
                if package is not None:
                    namespace = vars(package)
                    if attr in namespace:
                        saved_attrs.append((namespace, attr, namespace.pop(attr)))
                sys.modules.pop(name, None)
            sys.modules[target] = Opaque()
            failure = None
            try:
                if entry == 'strict':
                    a.integrity_observation()
                elif entry == 'diagnostic':
                    a._inventory_modules_diagnostic()
                elif entry == 'public':
                    ca.diagnostic_snapshot(deadline=time.monotonic() + 2)
                elif entry == 'direct':
                    inventory.inventory_modules(a, deadline=time.monotonic() + 2)
                else:
                    snapshot(a, deadline=time.monotonic() + 2)
            except BaseException as exc:
                failure = exc
            finally:
                sys.modules.pop(target, None)
                sys.modules.update(saved_modules)
                for namespace, attr, value in saved_attrs:
                    namespace[attr] = value
            assert calls == [], (entry, target, calls)
            assert isinstance(failure, ValueError), (entry, target, type(failure))
            assert a._opaque_state == 2, (entry, target, a._opaque_state)
            # Neither cleanup nor failed raw reporting may turn a refusal clean.
            a._unknown.clear()
            a._blocking_unknowns.clear()
            for reader in (a.latched_unknowns, lambda: a.quiet_unknown_partition(inventory=False)):
                try:
                    reader()
                except ValueError as exc:
                    assert str(exc) == 'opaque_state_unavailable'
                else:
                    raise AssertionError('cached reader accepted failed import')
            print('sticky-no-callback')
        '''), entry, target, cold, str(reason_fails), str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'sticky-no-callback'


@pytest.mark.parametrize('entry', ['strict', 'diagnostic', 'cached', 'poisoned_cached'])
@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('bounded', [False, True])
def test_observation_uses_retained_clock_before_classification(entry, warm, bounded):
    result = subprocess.run(
        [sys.executable, '-I', '-c', textwrap.dedent('''
            import sys, threading, time
            sys.path.insert(0, '.')
            from hermes_cli import code_attestation as ca
            from hermes_cli import code_inventory_diagnostics as ordinary
            from hermes_cli import code_attestation_snapshot
            entry, warm, bounded = sys.argv[1:]
            if warm == 'True':
                from hermes_cli import code_attestation_inventory
                ordinary._inventory_helper = code_attestation_inventory
            else:
                assert 'hermes_cli.code_attestation_inventory' not in sys.modules
                assert ordinary._inventory_helper is None
            a = object.__new__(ca.Attestation)
            a._lock = threading.RLock()
            a._modules = {}
            a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
            a._generation = 0
            a._settle = lambda **kw: None
            # File provenance is orthogonal; retain actual cut, observer,
            # opaque retention and reader logic, including all normal metadata.
            a._module_file = lambda *args: None
            ordinary.initialize_opaque_state(a)
            if entry == 'poisoned_cached':
                a._opaque_state = 2
            deadline = time.monotonic() + 2 if bounded == 'True' else None
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('opaque clock callback: ' + name)
            original = sys.modules['time']
            before = tuple(sys.modules)
            sys.modules['time'] = Opaque()
            error = None
            try:
                try:
                    if entry == 'strict':
                        a.integrity_observation(deadline=deadline)
                    elif entry == 'diagnostic':
                        a._inventory_modules_diagnostic(deadline=deadline)
                    else:
                        # Cached API has no deadline; also exercise the bounded
                        # observer directly without adding enumeration/imports.
                        with ordinary.InventoryObservation(a, enabled=False, deadline=deadline):
                            assert a._lock._is_owned()
                        a.quiet_unknown_partition(inventory=False)
                except BaseException as exc:
                    error = exc
                if entry.endswith('cached'):
                    assert tuple(sys.modules) == before
            finally:
                sys.modules['time'] = original
            assert calls == [], (entry, calls, error)
            assert not a._lock._is_owned()
            if entry == 'cached':
                assert error is None
                assert a.latched_unknowns() == ()
                assert a.quiet_unknown_partition(inventory=False) == ([], [])
            elif entry == 'poisoned_cached':
                assert isinstance(error, ValueError) and str(error) == 'opaque_state_unavailable'
                assert a._opaque_state == 2 and not a._unknown
            else:
                if entry == 'strict':
                    assert isinstance(error, ValueError) and str(error) == 'opaque_module_unattested'
                else:
                    assert error is None, error
                assert a._opaque_modules and 'opaque-module:1' in a._blocking_unknowns
                assert 'opaque-module:1' in a.latched_unknowns()
                blocking, extensions = a.quiet_unknown_partition(inventory=False)
                assert 'opaque-module:1' in blocking and not extensions
            print('retained-clock-ok')
        '''), entry, str(warm), str(bounded)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'retained-clock-ok'


@pytest.mark.parametrize('nested', [False, True])
def test_retained_clock_preserves_lock_body_exception(nested, monkeypatch):
    import threading
    from types import SimpleNamespace
    from hermes_cli import code_inventory_diagnostics as ordinary

    lock = threading.RLock()
    ledger = SimpleNamespace(_lock=lock)
    clock_reads = []
    def clock():
        clock_reads.append(True)
        return 100.0
    monkeypatch.setattr(ordinary, 'monotonic', clock)
    if nested:
        lock.acquire()
    try:
        with pytest.raises(LookupError, match='body sentinel'):
            with ordinary.InventoryObservation(ledger, enabled=False, deadline=101.0):
                assert lock._is_owned()
                raise LookupError('body sentinel')
        assert lock._is_owned() == nested
        assert clock_reads == [True]
    finally:
        if nested:
            lock.release()


def test_retained_clock_preserves_expired_acquisition(monkeypatch):
    import threading
    from types import SimpleNamespace
    from hermes_cli import code_inventory_diagnostics as ordinary

    lock = threading.RLock()
    ready, release = threading.Event(), threading.Event()
    def hold():
        with lock:
            ready.set()
            assert release.wait(10)
    owner = threading.Thread(target=hold)
    owner.start()
    try:
        assert ready.wait(5)
        monkeypatch.setattr(ordinary, 'monotonic', lambda: 100.0)
        with pytest.raises(TimeoutError, match='inventory budget exhausted'):
            with ordinary.InventoryObservation(SimpleNamespace(_lock=lock), enabled=False, deadline=99.0):
                pytest.fail('acquired foreign-held lock')
        assert not lock._is_owned()
    finally:
        release.set()
        owner.join(5)
    assert not owner.is_alive()
