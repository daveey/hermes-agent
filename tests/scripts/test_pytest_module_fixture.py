"""The explicit historical module runner preserves stdout and exit outcomes."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.fixtures.child_env import hermes_child_env


@pytest.mark.parametrize('exit_code', [0, 2, 7])
def test_module_oracle_has_active_test_backend_and_clean_stdout(tmp_path, exit_code):
    root = Path(__file__).resolve().parents[2]
    program = tmp_path / 'owned_protocol.py'
    program.write_text(
        'import json, os\n'
        'from pathlib import Path\n'
        'import persistence_assembly as assembly\n'
        'assert assembly._unit_tests()\n'
        'assert assembly._provider_for_home(Path(os.environ["HERMES_HOME"])) == "sqlite"\n'
        'print(json.dumps({"fixture": "active", "argument": __import__("sys").argv[1]}), flush=True)\n'
        f'raise SystemExit({exit_code})\n')
    home = tmp_path / 'home'
    home.mkdir()
    env = hermes_child_env(('PATH', 'LANG', 'TZ'), HERMES_HOME=str(home),
                          PYTHONPATH=str(root) + os.pathsep + str(tmp_path))
    result = subprocess.run([sys.executable, '-m', 'tests.fixtures.pytest_module',
                             'owned_protocol', 'argument-bytes'], cwd=root, env=env,
                            capture_output=True, text=True, timeout=45, check=False)
    assert json.loads(result.stdout) == {'fixture': 'active', 'argument': 'argument-bytes'}
    assert result.returncode == exit_code, result.stderr


@pytest.mark.parametrize('mode', ['path', 'command'])
@pytest.mark.parametrize('exit_value, expected', [(None, 0), (0, 0), (2, 2), (7, 7), ('refused', 1)])
def test_script_oracle_preserves_protocol_and_system_exit(tmp_path, mode, exit_value, expected):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'home'
    home.mkdir()
    source = (
        'import json, os, sys\n'
        'from pathlib import Path\n'
        'import persistence_assembly as assembly\n'
        'assert assembly._unit_tests()\n'
        'assert assembly._provider_for_home(Path(os.environ["HERMES_HOME"])) == "sqlite"\n'
        'assert __name__ == "__main__"\n'
        'print(json.dumps({"argument": sys.argv[1]}), flush=True)\n'
        f'raise SystemExit({exit_value!r})\n')
    script = tmp_path / 'oracle.py'
    if mode == 'path':
        (tmp_path / 'owned_sibling.py').write_text('VALUE = "script-directory"\n')
        source = 'from owned_sibling import VALUE\nassert VALUE == "script-directory"\n' + source
    script.write_text(source)
    arguments = ['-c', source] if mode == 'command' else [str(script)]
    env = hermes_child_env(('PATH', 'LANG', 'TZ'), HERMES_HOME=str(home), PYTHONPATH=str(root))
    result = subprocess.run([sys.executable, '-m', 'tests.fixtures.pytest_script',
                             *arguments, 'exact-argument'], cwd=root, env=env,
                            capture_output=True, text=True, timeout=45, check=False)
    assert result.returncode == expected, result.stderr
    assert json.loads(result.stdout) == {'argument': 'exact-argument'}
    if isinstance(exit_value, str):
        assert result.stderr.strip() == exit_value


def test_ordinary_child_does_not_inherit_test_backend(tmp_path):
    root = Path(__file__).resolve().parents[2]
    env = hermes_child_env(('PATH', 'LANG', 'TZ'), HERMES_HOME=str(tmp_path), PYTHONPATH=str(root))
    # Even pytest's inherited environment is not permission to select SQLite.
    env['PYTEST_CURRENT_TEST'] = 'historical-parent (call)'
    source = (
        'import persistence_assembly as assembly\n'
        'from tests._fixtures.persistence_backend import install\n'
        'from pathlib import Path\n'
        'install()\n'
        'assert not assembly._unit_tests()\n'
        'assert assembly._provider_for_home(Path(__import__("os").environ["HERMES_HOME"])) == "aurora"\n')
    result = subprocess.run([sys.executable, '-c', source], cwd=root, env=env,
                            capture_output=True, text=True, timeout=45, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
