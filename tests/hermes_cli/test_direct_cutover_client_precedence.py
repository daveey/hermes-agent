"""Named-home client source precedence must survive mixed alias spellings."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import aurora_env, direct_cutover as cutover


@pytest.fixture
def homes(tmp_path, monkeypatch):
    for key in (*aurora_env.URL_ENV_KEYS, *aurora_env.TOKEN_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / 'root'
    home = root / 'profiles' / 'named'
    home.mkdir(parents=True)
    return root, home


@pytest.mark.parametrize('source', ['environment', 'profile'])
@pytest.mark.parametrize('url_key', aurora_env.URL_ENV_KEYS)
@pytest.mark.parametrize('token_key', aurora_env.TOKEN_ENV_KEYS)
def test_alias_source_precedence(homes, monkeypatch, source, url_key, token_key):
    root, home = homes
    (root / 'aurora-cp.env').write_text(
        'HERMES_CONTROL_PLANE_URL=http://root.invalid\nHERMES_CONTROL_PLANE_TOKEN=root-token\n')
    values = {url_key: 'http://selected.invalid/', token_key: 'selected-token'}
    if source == 'environment':
        (home / 'aurora-cp.env').write_text(
            'HERMES_CONTROL_PLANE_URL=http://profile.invalid\nHERMES_CONTROL_PLANE_TOKEN=profile-token\n')
        for key, value in values.items():
            monkeypatch.setenv(key, value)
    else:
        (home / 'aurora-cp.env').write_text(''.join(f'{k}={v}\n' for k, v in values.items()))
    seen = []
    monkeypatch.setattr(cutover, 'ControlPlaneClient', lambda url, *, token: seen.append((url, token)))
    cutover.configured_client(home, root)
    assert seen == [('http://selected.invalid', 'selected-token')]


def test_cli_sends_only_to_explicit_environment_destination(homes, tmp_path):
    root, home = homes
    (root / 'install_id').write_text('a' * 32 + '\n')
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.server.server_port, self.path, self.headers['Authorization'], body))
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_args):
            pass

    servers = [ThreadingHTTPServer(('127.0.0.1', 0), Handler) for _ in range(2)]
    threads = [threading.Thread(target=s.serve_forever) for s in servers]
    for thread in threads:
        thread.start()
    try:
        wrong, selected = [f'http://127.0.0.1:{s.server_port}' for s in servers]
        (root / 'aurora-cp.env').write_text(
            f'HERMES_CONTROL_PLANE_URL={wrong}\nHERMES_CONTROL_PLANE_TOKEN=root-token\n')
        env = dict(os.environ, HERMES_AURORA_CP_URL=selected,
                   HERMES_CP_API_TOKEN='explicit-token', HERMES_HOME=str(home))
        result = subprocess.run(
            [sys.executable, '-m', 'hermes_cli.direct_cutover', 'initialize',
             '--home', str(home), '--root-home', str(root), '--evidence', str(tmp_path / 'evidence')],
            cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 1, result.stdout + result.stderr
        assert len(requests) == 1, result.stdout + result.stderr
        port, path, authorization, body = requests[0]
        assert port == servers[1].server_port
        assert path == cutover.ENSURE
        assert authorization == 'Bearer explicit-token'
        assert body['profile_home'] == str(home)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)
