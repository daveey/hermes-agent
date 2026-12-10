"""Production defaults and explicit legacy selectors fail closed without SQLite."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import persistence_assembly as assembly
from persistence.core.errors import CapabilityUnsupported


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(assembly, '_unit_tests', lambda: False)
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_SESSIONS', raising=False)


def test_unconfigured_production_home_selects_aurora(tmp_path, production):
    before = set(tmp_path.iterdir())
    assert assembly._provider_for_home(tmp_path) == 'aurora'
    assert set(tmp_path.iterdir()) == before


def test_explicit_sqlite_is_not_a_production_escape_hatch(tmp_path, production):
    (tmp_path / 'config.yaml').write_text('persistence:\n  provider: sqlite\n')
    with pytest.raises(CapabilityUnsupported, match='sqlite_test_only'):
        assembly._provider_for_home(tmp_path)
    with pytest.raises(CapabilityUnsupported, match='sqlite_test_only'):
        assembly._assemble('sqlite', {str(tmp_path): tmp_path / 'state.db'})
    with pytest.raises(CapabilityUnsupported, match='sqlite_test_only'):
        assembly.storage_health(assembly.profile_scope(home=tmp_path))
    assert not (tmp_path / 'state.db').exists()


def test_fresh_interpreter_never_opens_sqlite(tmp_path):
    source = '''
import sys
from pathlib import Path
import persistence_assembly as p

def veto(event, args):
    if event == 'sqlite3.connect':
        raise AssertionError('Production opened SQLite')
    if event == 'import' and args[0].split('.')[0] in {'tests', 'sqlite3', '_sqlite3'}:
        raise AssertionError('Production imported a SQLite driver or test fixture: ' + args[0])
sys.addaudithook(veto)
from storage_errors import classify_persistence_error, is_lock_contention
from persistence.core.errors import StoreContention, CapabilityUnsupported
assert classify_persistence_error(StoreContention('held')) == 'locked'
assert is_lock_contention(StoreContention('held'))
home = Path(sys.argv[1])
assert not p._unit_tests()
assert p._provider_for_home(home) == 'aurora'
with p.live_stores() as stores:
    assert stores == []
assert p.close_stores_under(home) == 0
assert p.close_all_stores() == 0
before = set(home.rglob('*'))
from hermes_cli import kanban_db, kanban_db_dispatch
try:
    kanban_db.build_worker_context(None, 'retired-task')
except RuntimeError as error:
    assert 'Local Kanban storage has been retired' in str(error)
else:
    raise AssertionError('Retired local Kanban context did not refuse')
assert set(home.rglob('*')) == before
try:
    p._assemble('sqlite', {str(home): home / 'state.db'})
except CapabilityUnsupported:
    pass
else:
    raise AssertionError('SQLite selected outside active pytest')
assert not (home / 'state.db').exists()
'''
    env = {k: v for k, v in os.environ.items() if k not in {'HERMES_AURORA_PRIMARY', 'HERMES_AURORA_SESSIONS'}}
    result = subprocess.run([sys.executable, '-c', source, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=90, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
