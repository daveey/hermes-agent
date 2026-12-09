"""Normal file/context consumers must not acquire even an SQLite module import."""
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.child_env import hermes_child_env


@pytest.mark.parametrize('module', [
    'agent.context_references', 'hermes_cli.web_routers.files',
    'persistence.aurora.coordination_cp.relational_bindings',
])
def test_runtime_file_consumer_imports_without_sqlite(module, tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = '''
import builtins, importlib, sys
original = builtins.__import__
def guarded(name, *args, **kwargs):
    if name.split('.')[0] in {'sqlite3', '_sqlite3', 'pysqlite3', 'apsw'}:
        raise AssertionError('production SQLite import: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
importlib.import_module(sys.argv[1])
assert 'sqlite3' not in sys.modules and '_sqlite3' not in sys.modules
'''
    child = subprocess.run([sys.executable, '-c', source, module], cwd=root,
        env=hermes_child_env(('PATH', 'LANG', 'TZ'), HERMES_HOME=str(tmp_path)),
        capture_output=True, text=True, timeout=30, check=False)
    assert child.returncode == 0, child.stdout + child.stderr
