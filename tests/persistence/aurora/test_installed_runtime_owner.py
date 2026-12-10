"""Installed-style bootstrap over real HTTP, disposable identity, and SQLite vetoes.

The HTTP service is an injected external adapter, not a PostgreSQL qualification.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from hermes_cli._launchers import runtime_command


CODE = '''
import sqlite3

def veto(*args, **kwargs):
    raise AssertionError('SQLite entry point forbidden, including :memory:')
sqlite3.connect = veto
sqlite3.dbapi2.connect = veto
from persistence_assembly import open_persistence, profile_scope
from persistence.core.errors import StoreUnavailable
try:
    with open_persistence(profile_scope()) as store:
        assert store.runtime.begin_epoch(instance_id='installed') == 1
        assert store.runtime.current_epoch() == 1
except StoreUnavailable:
    if not __import__('os').environ.get('EXPECT_DEAD_CP'):
        raise
    print('dead-cp-refused')
else:
    assert not __import__('os').environ.get('EXPECT_DEAD_CP')
    print('physical-epoch-ok')
'''


def run_installed(home, url, *, dead=False):
    env = dict(os.environ, HERMES_AURORA_PHYSICAL_OWNER='1', HERMES_HOME=str(home), HERMES_CONTROL_PLANE_URL=url,
               HERMES_AURORA_CP_URL=url, HERMES_CONTROL_PLANE_TOKEN='fixture-token')
    for flag in ('HERMES_AURORA_PRIMARY', 'HERMES_AURORA_SESSIONS', 'EXPECT_DEAD_CP'):
        env.pop(flag, None)
    if dead:
        env['EXPECT_DEAD_CP'] = '1'
    root = Path(__file__).resolve().parents[3]
    command = runtime_command(root, code=CODE, python=sys.executable, home=home)
    return subprocess.run(command, env=env, cwd=home, text=True, capture_output=True, timeout=60, check=False)


@pytest.mark.parametrize('named', [False, True])
def test_installed_style_physical_epoch_and_dead_cp(tmp_path, named):
    root = tmp_path / 'install'
    root.mkdir()
    (root / 'install_id').write_text('c' * 32 + '\n', encoding='utf-8')
    home = root / 'profiles' / 'work' if named else root
    home.mkdir(parents=True, exist_ok=True)
    (home / 'config.yaml').write_text('persistence:\n  provider: aurora\n', encoding='utf-8')
    calls = []
    state = {'epoch': None, 'revision': 0, 'instance_id': None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, self.server):
                return
            calls.append((self.path, body))
            assert body['install_id'] == 'c' * 32
            assert body['profile_home'] == str(home)
            if self.path == '/v1/coordination/runtime/epochs':
                assert body['expected_revision'] == state['revision']
                state.update(epoch=1, revision=1, instance_id=body['instance_id'])
            elif self.path != '/v1/coordination/runtime/latest':
                self.send_error(403, 'remote_epoch_forbidden')
                return
            payload = json.dumps(state).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = run_installed(home, f'http://127.0.0.1:{server.server_port}')
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'physical-epoch-ok' in result.stdout
        assert [path for path, _ in calls] == [
            '/v1/coordination/runtime/latest', '/v1/coordination/runtime/epochs',
            '/v1/coordination/runtime/latest',
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    # A bound, non-listening socket excludes accidental foreign service reuse.
    with socket.socket() as dead:
        dead.bind(('127.0.0.1', 0))
        result = run_installed(home, f'http://127.0.0.1:{dead.getsockname()[1]}', dead=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'dead-cp-refused' in result.stdout
    assert not list(root.rglob('*.db'))
    assert (root / 'install_id').read_text(encoding='utf-8') == 'c' * 32 + '\n'
