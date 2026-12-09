"""Fixture subprocesses enter a real pytest call, then lose test-only storage access."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("fail", [False, True], ids=["pass", "assertion-fails"])
def test_fixture_process_owns_its_test_context_and_propagates_assertions(tmp_path, fail):
    source = '''
import os
import sys
from pathlib import Path
import persistence_assembly as storage
from persistence import CapabilityUnsupported
from tests.fixtures.pytest_process import run_fixture

home = Path(sys.argv[1])
assert not storage._unit_tests()
assert storage._provider_for_home(home) == 'aurora'

def probe():
    assert os.environ['PYTEST_CURRENT_TEST'].endswith('(call)')
    assert storage._unit_tests()
    with storage.open_persistence(storage.profile_scope(home=home), eager=True) as handle:
        assert handle.scope.profile_dir == home
    assert (home / 'state.db').exists()
    assert sys.argv[2] == 'False', 'fixture assertion was exercised'

status = run_fixture(probe)
# Merely retaining the imported pytest module is not an availability fallback.
assert not storage._unit_tests()
assert storage._provider_for_home(home) == 'aurora'
try:
    storage._assemble('sqlite', {str(home): home / 'state.db'})
except CapabilityUnsupported:
    pass
else:
    raise AssertionError('SQLite escaped the active pytest call')
raise SystemExit(status)
'''
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('PYTEST_') and key not in {'HERMES_AURORA_PRIMARY', 'HERMES_AURORA_SESSIONS'}}
    env['HERMES_HOME'] = str(tmp_path)
    result = subprocess.run([sys.executable, '-c', source, str(tmp_path), str(fail)],
                            cwd=Path(__file__).resolve().parents[1], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=False, timeout=90)
    assert result.returncode == int(fail), result.stdout + result.stderr
    assert ('fixture assertion was exercised' in result.stdout) == fail
    assert (tmp_path / 'state.db').exists()
