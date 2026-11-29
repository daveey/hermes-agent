"""Real cold stdlib imports, not a graph-shaped synthetic success fixture."""
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize('entry', ['dataclasses', 'inventory', 'snapshot'])
@pytest.mark.parametrize('target', ['', 'ast', 'dis', 'opcode', '_opcode', 'copyreg',
                                    'annotationlib', '_opcode_metadata', '_tokenize', 'contextlib', 'warnings', 'org'])
def test_cold_stdlib_closure_preserves_healthy_imports(entry, target, tmp_path):
    result = subprocess.run(
        [sys.executable, '-I', '-c', textwrap.dedent('''
            import sys, threading
            from pathlib import Path
            sys.path.insert(0, '.')
            from hermes_cli import code_attestation as ca
            from hermes_cli import code_inventory_diagnostics as ordinary
            entry, target = sys.argv[1:]
            value = object.__new__(ca.Attestation)
            value._lock = threading.RLock()
            value._unknown, value._blocking_unknowns = set(), set()
            value._extension_unknowns = set()
            value._generation = 0
            ordinary.initialize_opaque_state(value)
            cold = ('dataclasses', 'copy', 'copyreg', 'inspect', 'ast', 'dis',
                    'opcode', '_opcode', '_opcode_metadata', 'annotationlib',
                    'importlib', 'importlib.machinery',
                    'linecache', 'tokenize', 'json', 'json.decoder', 'json.encoder',
                    'json.scanner', '_json', 'hermes_cli.code_attestation_inventory',
                    'hermes_cli.code_attestation_snapshot')
            for name in cold:
                parent, _, child = name.rpartition('.')
                package = sys.modules.get(parent)
                if package is not None:
                    vars(package).pop(child, None)
                sys.modules.pop(name, None)
            assert 'dataclasses' not in sys.modules
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('opaque import callback: ' + name)
            # Unrelated opaque logging is permitted by prerequisite checking;
            # it is not silently accepted by ordinary integrity inventory.
            sys.modules['logging'] = Opaque()
            if target:
                sys.modules[target] = Opaque()
            root = {'dataclasses': 'dataclasses',
                    'inventory': 'hermes_cli.code_attestation_inventory',
                    'snapshot': 'hermes_cli.code_attestation_snapshot'}[entry]
            failure = None
            try:
                ordinary.preflight_inventory_import(value, root)
                loaded = __import__(root, fromlist=['__name__'])
                assert loaded.__name__ == root
                if entry == 'dataclasses':
                    @loaded.dataclass
                    class Healthy:
                        number: int = 1
                    assert Healthy().number == 1
            except BaseException as exc:
                failure = exc
            assert calls == [], (entry, target, calls)
            used = bool(target) and {
                'annotationlib': sys.version_info >= (3, 14),
                '_opcode_metadata': sys.version_info >= (3, 13),
                '_tokenize': sys.version_info >= (3, 12),
                'contextlib': sys.version_info < (3, 14),
                'warnings': sys.version_info < (3, 13),
                'org': sys.version_info < (3, 12),
            }.get(target, True)
            if used:
                assert isinstance(failure, ValueError), (entry, target, failure)
                assert value._opaque_state == 2
                value._unknown.clear()
                value._blocking_unknowns.clear()
                try:
                    value.latched_unknowns()
                except ValueError as exc:
                    assert str(exc) == 'opaque_state_unavailable'
                else:
                    raise AssertionError('poison lost')
            else:
                assert failure is None, (entry, failure)
                assert value._opaque_state == 0
                assert not value._unknown
            print('cold-import-checked')
        '''), entry, target],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'cold-import-checked'
