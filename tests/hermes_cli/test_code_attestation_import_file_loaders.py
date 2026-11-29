"""Real cold source/cached/sourceless helper imports, before opaque callbacks."""
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize('layout', ['source', 'cached', 'sourceless'])
@pytest.mark.parametrize('binding', ['healthy', 'absent', 'opaque', 'subclass'])
def test_cold_file_loader_operand(layout, binding, tmp_path):
    result = subprocess.run(
        [sys.executable, '-I', '-c', textwrap.dedent('''
            import sys, threading, shutil, py_compile, importlib.util
            from pathlib import Path
            sys.path.insert(0, '.')
            import hermes_cli
            from hermes_cli import code_attestation as ca
            from hermes_cli import code_inventory_diagnostics as ordinary
            layout, binding, root = sys.argv[1:]
            root = Path(root)
            name = 'hermes_cli.code_attestation_inventory'
            assert name not in sys.modules
            assert ordinary._inventory_helper is None
            # Execute the actual helper through each standard file loader, not
            # an invented import hook. No source assertions or live-home writes.
            source = Path(hermes_cli.__file__).parent / 'code_attestation_inventory.py'
            target = root / source.name
            shutil.copyfile(source, target)
            if layout != 'source':
                cache = (str(target.with_suffix('.pyc')) if layout == 'sourceless'
                         else importlib.util.cache_from_source(str(target)))
                py_compile.compile(str(target), cfile=cache, doraise=True)
                if layout == 'sourceless':
                    target.unlink()
            else:
                cache = importlib.util.cache_from_source(str(target))
                assert not Path(cache).exists()
            hermes_cli.__path__.insert(0, str(root))
            sys.dont_write_bytecode = True
            a = object.__new__(ca.Attestation)
            a._lock = threading.RLock()
            a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
            a._generation = 0
            ordinary.initialize_opaque_state(a)
            calls = []
            class Opaque:
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('opaque file loader callback: ' + name)
            class ModuleSubclass(type(sys)):
                def __getattribute__(self, name):
                    calls.append(name)
                    raise AssertionError('subclass file loader callback: ' + name)
            def fail_reason(*args):
                raise MemoryError('optional reason allocation')
            original = sys.modules['_io']
            if binding == 'opaque':
                sys.modules['_io'] = Opaque()
            elif binding == 'subclass':
                sys.modules['_io'] = ModuleSubclass('_io')
            elif binding == 'absent':
                del sys.modules['_io']
            opened = []
            def observe_open(event, args):
                if event == 'open' and type(args[0]) is str:
                    opened.append(args[0])
            sys.addaudithook(observe_open)
            a.mark_unknown = fail_reason
            failure = None
            loaded = None
            try:
                loaded = ordinary._resolve_inventory_helper(a)
            except BaseException as exc:
                failure = exc
            finally:
                sys.modules['_io'] = original
            assert calls == [], calls
            if binding in ('healthy', 'absent'):
                assert failure is None, failure
                suffix = '.pyc' if layout == 'sourceless' else '.py'
                assert Path(loaded.__file__) == target.with_suffix(suffix)
                assert type(loaded.__loader__).__name__ == (
                    'SourcelessFileLoader' if layout == 'sourceless' else 'SourceFileLoader')
                assert a._opaque_state == 0 and not a._unknown
                assert cache in opened
                if layout == 'source':
                    assert str(target) in opened
                    assert not Path(cache).exists()
                else:
                    assert str(target) not in opened
            else:
                assert isinstance(failure, ValueError), failure
                assert a._opaque_state == 2
                assert loaded is None and name not in sys.modules
                assert ordinary._inventory_helper is None
                assert not a._unknown and not a._blocking_unknowns
                for reader in (a.latched_unknowns,
                               lambda: a.quiet_unknown_partition(inventory=False)):
                    try:
                        reader()
                    except ValueError as exc:
                        assert str(exc) == 'opaque_state_unavailable'
                    else:
                        raise AssertionError('restored loader erased poison')
            print('file-loader-checked')
        '''), layout, binding, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
        timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'file-loader-checked'
