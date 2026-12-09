"""Execute the canonical finite CLI through a real gateway, native SDK and durable receipt."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from tests.fixtures.child_env import hermes_child_env
from tests.gateway.test_normal_runtime_boot import control
from tests.waiting import wait_until


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('overlay', ['', 'model', 'auth'], ids=['native', 'model-escape', 'auth-escape'])
def test_class_oneshot_native_send_and_terminal_receipt(tmp_path, overlay):
    root = Path(__file__).resolve().parents[2]
    home, user, work = tmp_path / 'state', tmp_path / 'user', tmp_path / 'work'
    for path in (home, user, work):
        path.mkdir()
    route = dict(provider='anthropic', model='claude-sonnet-4-5', billing='subscription', weight=1,
                 eligible=True, funding_verified=True,
                 capabilities={'tools': True, 'streaming': True, 'context_tokens': 200000})
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False}, 'streaming': {'enabled': True},
        'model': {'provider': 'auto', 'default': 'class:deep'},
        'model_routing': {'enabled': True, 'enforce_subscription_only': True, 'routes': {'deep': [route]}},
        'auxiliary': {'title_generation': {'enabled': False}},
        'fallback_providers': [{'provider': 'openrouter', 'model': 'paid-must-not-run'}]}))
    (home / 'auth.json').write_text(json.dumps({'credential_pool': {'anthropic': [
        dict(id='fixture-oauth', provider='anthropic', auth_type='oauth', source='manual',
             priority=0, access_token='sk-ant-oat-test', label='fixture')
    ]}}))
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               PYTHONUNBUFFERED='1', HERMES_DISABLE_LAZY_INSTALLS='1', SUBSCRIPTION_PROBE_OVERLAY=overlay)
    usage = tmp_path / 'usage.json'
    with (home / 'gw.log').open('w') as log:
        daemon = subprocess.Popen([sys.executable, str(root / 'tests/gateway/fixtures/subscription_class_probe.py')],
                                  cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            def ready():
                if daemon.poll() is not None:
                    return True
                try:
                    return control(home, 'identify').get('state') == 'ready'
                except (OSError, ValueError):
                    return False
            assert wait_until(ready, timeout=60), (home / 'gw.log').read_text()
            assert daemon.poll() is None, (home / 'gw.log').read_text()
            result = subprocess.run([sys.executable, '-m', 'tests.fixtures.pytest_module', 'hermes_cli.main', '--ignore-rules', '-t', 'todo',
                '-m', 'class:deep', '--usage-file', str(usage), '-z', 'reply OK', 'chat',
                '--format', 'stream-json', '--oneshot'], cwd=work, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
            if overlay:
                assert result.returncode != 0, (result.stdout, result.stderr)
                receipt = json.loads(usage.read_text())
                assert receipt['completed'] is False and receipt['failed'] is True
                assert not (home / 'peer.jsonl').exists(), (home / 'peer.jsonl').read_text()
                return
            assert result.returncode == 0, (result.stdout, result.stderr, (home / 'gw.log').read_text())
            terminal = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
            terminal = next(event for event in terminal if event.get('type') == 'result')
            receipt = json.loads(usage.read_text())
            assert terminal['text'] == 'OK' and terminal['exit_code'] == 0
            assert receipt['completed'] is True and receipt['failed'] is False
            assert receipt['session_id'] == terminal['session_id'] and receipt['session_id'].startswith('local-')
            assert (receipt['model'], receipt['provider']) == ('claude-sonnet-4-5', 'anthropic')
            assert receipt['served_model'] is None
        finally:
            if daemon.poll() is None:
                daemon.send_signal(signal.SIGINT)
                try:
                    daemon.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=5)
