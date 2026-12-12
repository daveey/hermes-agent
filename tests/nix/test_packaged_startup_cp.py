"""Real gateway startup over the Nix backend-selection test's loopback CP.

This proves the consumer fixture, not PostgreSQL durability or CP internals.
The packaged Electron/Cage selection assertion still runs in the Nix check.
"""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.test_normal_runtime_boot import control
from tests.waiting import wait_until

ROOT = Path(__file__).resolve().parents[2]


def fixture_module():
    spec = importlib.util.spec_from_file_location('packaged_startup_cp', ROOT / 'nix/tests/aurora_cp.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unenrolled_owner_and_unknown_routes_are_refused(tmp_path):
    state = fixture_module().StartupState()
    body = dict(install_id='a' * 32, profile_home=str(tmp_path))
    assert state.dispatch('POST', '/v1/coordination/runtime/latest', body)[0] == 409
    assert state.dispatch('POST', '/v1/coordination/bootstrap/ensure', body)[0] == 200
    assert state.dispatch('POST', '/v1/unsupported', body)[0] == 404
    assert state.unhandled == [('POST', '/v1/unsupported', body)]


def test_hosted_publication_fixture_uses_one_clock_and_detaches_rows(tmp_path):
    state = fixture_module().StartupState()
    owner = dict(install_id='a' * 32, profile_home=str(tmp_path))
    prefix = '/v1/coordination/'
    state.dispatch('POST', prefix + 'bootstrap/ensure', owner)
    def call(route, **params):
        return state.dispatch('POST', prefix + route, dict(owner, **params))
    _, before = call('hosted/read')
    snapshot = before['snapshot']
    snapshot['hosted_rooms'] = [{'room_id': 'one'}]
    assert call('hosted/replace', expected_revision=0, snapshot=snapshot) == (200, {'revision': 1})
    snapshot['hosted_rooms'][0]['room_id'] = 'detached'
    assert call('hosted/read')[1]['snapshot']['hosted_rooms'] == [{'room_id': 'one'}]
    assert call('hosted-attachments/replace', expected_revision=0, snapshot=snapshot, new_blobs=[])[0] == 409
    assert call('hosted-attachments/replace', expected_revision=1, snapshot=snapshot, new_blobs=[]) == (200, {'revision': 2})
    assert call('hosted/read')[1]['snapshot'] == snapshot
    assert not state.unhandled


def test_worker_graph_fixture_preserves_rows_and_rejects_stale_cuts(tmp_path):
    state = fixture_module().StartupState()
    owner = dict(install_id='a' * 32, profile_home=str(tmp_path))
    prefix = '/v1/coordination/'
    state.dispatch('POST', prefix + 'bootstrap/ensure', owner)
    def call(route, **params):
        return state.dispatch('POST', prefix + route, dict(owner, **params))
    _, before = call('worker-graph/read')
    clocks = before['revisions']
    changes = [dict(table='authority.receipts', deletes=[], puts=[
        dict(key='a', value='one'), dict(key='b', value=None)])]
    status, written = call('worker-graph/patch', expected_revisions=clocks, changes=changes)
    assert status == 200
    assert written['revisions'] == {key: value + 1 for key, value in clocks.items()}
    assert call('worker-graph/patch', expected_revisions=clocks, changes=changes)[0] == 409
    _, current = call('worker-graph/read')
    assert current['authority']['receipts'] == changes[0]['puts']
    current['authority']['receipts'][0]['value'] = 'detached'
    assert call('worker-graph/read')[1]['authority']['receipts'][0]['value'] == 'one'
    edits = [dict(table='authority.receipts', deletes=[dict(key='a')],
                  puts=[dict(key='c', value='three')], moves=[dict(key='b')])]
    assert call('worker-graph/patch', expected_revisions=written['revisions'], changes=edits)[0] == 200
    _, current = call('worker-graph/read')
    assert current['authority']['receipts'] == [dict(key='c', value='three'), dict(key='b', value=None)]
    replacement = {key: current[key] for key in current if key != 'revisions'}
    assert call('worker-graph/replace', expected_revisions=clocks, **replacement)[0] == 409
    assert call('worker-graph/replace', expected_revisions=current['revisions'], **replacement)[0] == 200
    assert call('runtime/sessions/generation-row', expected_revisions=clocks, session_id='absent')[0] == 409
    clocks = call('worker-graph/read')[1]['revisions']
    assert call('runtime/sessions/generation-row', expected_revisions=clocks, session_id='absent') == (200, {'session': None})
    assert not state.unhandled


@pytest.mark.platforms('linux')
def test_real_gateway_reaches_ready_without_sqlite_or_pytest_child(tmp_path):
    home = tmp_path / 'state'
    user = tmp_path / 'user'
    user.mkdir()
    with fixture_module().startup_cp(home) as cp:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('HERMES_', 'AURORA_', 'CONTROL_PLANE_', 'PYTEST_'))}
        env.update(HOME=str(user), HERMES_HOME=str(home), HERMES_DISABLE_LAZY_INSTALLS='1',
                   PYTHONPATH=str(ROOT), PYTHONUNBUFFERED='1', **cp.env)
        (home / 'config.yaml').write_text(json.dumps({'gateway': {'multiplex_profiles': False}}))
        init = subprocess.run([sys.executable, '-m', 'hermes_cli.direct_cutover', 'initialize',
            '--home', str(home), '--root-home', str(home), '--evidence', str(tmp_path / 'evidence')],
            cwd=ROOT, env=env, text=True, capture_output=True, timeout=30, check=False)
        assert init.returncode == 0, init.stdout + init.stderr
        log_path = tmp_path / 'gateway.log'
        with log_path.open('w') as output:
            child = subprocess.Popen([sys.executable, '-m', 'gateway.run'], cwd=ROOT, env=env,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            try:
                def ready():
                    assert child.poll() is None, log_path.read_text()
                    with contextlib.suppress(OSError, ValueError, AssertionError):
                        return control(home, 'identify').get('state') == 'ready'
                    return False
                wait_until(ready, timeout=60, what='real Aurora-only gateway startup')
                assert not cp.unhandled, cp.unhandled
                assert any(path == '/v1/runtime/epochs' for _, path, _ in cp.calls)
                assert not any('/authority/receipt' in path for _, path, _ in cp.calls)
                assert not list(home.rglob('*.db'))
                assert 'falling back to JSONL' not in log_path.read_text()
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
