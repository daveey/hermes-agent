"""Origin acceptance must be authoritative, exact, private, and replayable."""
import io
import json
from unittest.mock import Mock

import pytest

from hermes_cli.aurora_origin import receiver
from hermes_cli.aurora_origin.owner import _digest
from hermes_cli.control_plane import ControlPlaneError


def request():
    owner = {'gateway': 'owner', 'profile': 'work', 'board': 'default', 'task_id': 't_one'}
    origin = {'gateway': 'origin', 'profile': 'default', 'session': 'chat'}
    return {'id': 'ob-one', 'from': 'gw:owner', 'to_gw': 'origin', 'coll': 'sessions',
            'key': 'default/chat', 'action': 'origin-bind', 'base_version': None,
            'args': {'binding': {'binding_id': 'oc-one', 'version': 1, 'owner': owner,
                                'origin': origin, 'task_record_key': 'work/default/t_one',
                                'publication_version': 7}}}


def receipt(envelope):
    binding = envelope['args']['binding']
    return {'status': 'accepted', 'request_id': envelope['id'],
            'binding_id': binding['binding_id'], 'owner': binding['owner'],
            'origin': binding['origin'], 'binding_hash': _digest(binding),
            'publication_version': 7, 'resolved_session': 'compressed-chat',
            'server_extension': {'preserved': True}}


def test_exact_request_and_receipt_replay():
    envelope = request()
    envelope['server_metadata'] = {'stamp': 'preserve'}
    result = receipt(envelope)
    client = Mock()
    client._request.return_value = result
    for _ in range(2):
        assert receiver.receive(envelope, client, profile='default', publisher_token='origin-secret') is result
    assert client._request.call_count == 2
    client._request.assert_called_with('POST', '/v1/origins/accept', body={'request': envelope},
                                       publisher_token='origin-secret')


@pytest.mark.parametrize('field,value', [
    ('status', 'pending'), ('request_id', 'other'), ('binding_id', 'other'),
    ('owner', {}), ('origin', {}), ('binding_hash', 'wrong'),
    ('publication_version', True), ('publication_version', 6),
    ('resolved_session', ''), ('resolved_session', ' '), ('resolved_session', None)])
def test_unverified_receipt_cannot_succeed(field, value):
    envelope = request()
    result = receipt(envelope)
    result[field] = value
    client = Mock()
    client._request.return_value = result
    with pytest.raises(ValueError, match='origin_authoritative_receipt_invalid'):
        receiver.receive(envelope, client, profile='default', publisher_token='secret')


@pytest.mark.parametrize('field,value', [('key', 'work/chat'), ('to_gw', 'owner'),
    ('from', 'gw:origin'), ('action', 'origin-reconcile-legacy'), ('base_version', 1),
    ('coll', 'tasks'), ('id', 'bad/id'), ('args', {'binding': {}})])
def test_bad_envelope_rejected_before_io(field, value):
    envelope = request()
    envelope[field] = value
    client = Mock()
    with pytest.raises(ValueError):
        receiver.receive(envelope, client, profile='default', publisher_token='secret')
    client._request.assert_not_called()


def test_missing_secret_profile_and_delegated_context_refuse():
    from agent.delegation_context import delegated_child_context
    client = Mock()
    for token, profile in [(None, 'default'), ('', 'default'), ('secret', 'work')]:
        with pytest.raises(ValueError):
            receiver.receive(request(), client, profile=profile, publisher_token=token)
    with delegated_child_context(), pytest.raises(ValueError):
        receiver.receive(request(), client, profile='default', publisher_token='secret')
    client._request.assert_not_called()


@pytest.mark.parametrize('status,expected', [(401, 'rejected'), (403, 'rejected'),
    (409, 'rejected'), (500, 'pending'), (None, 'pending')])
def test_actual_parser_dispatch_sanitizes_errors(monkeypatch, capsys, status, expected):
    from hermes_cli import _startup_fast
    # The runner already put this checkout on sys.path. Do not resolve its
    # managed dependency-store entries against the real Hermes home on import.
    monkeypatch.setattr(_startup_fast, 'ensure_project_root_on_path', lambda: None)
    import sys
    argv = ['hermes', '-p', 'default', 'kanban', 'origin-bind', '--request-file', '-', '--json']
    monkeypatch.setattr(sys, 'argv', argv)
    from hermes_cli import aurora_kanban, kanban, main
    main._apply_profile_override()
    parser, _ = main._build_cli_parser()
    args = parser.parse_args(sys.argv[1:])
    client = Mock()
    client._request.side_effect = ControlPlaneError('PRIVATE CHAT SECRET', status=status)
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    monkeypatch.setattr(aurora_kanban, 'AuroraKanbanClient', lambda **kwargs: client)
    monkeypatch.setattr(receiver, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(receiver, 'get_secret_str', lambda key: 'secret')
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(request())))
    monkeypatch.setattr(kanban.kb, 'init_db', Mock(side_effect=AssertionError('SQLite forbidden')))
    assert args.func(args) != 0
    output = capsys.readouterr()
    assert 'PRIVATE' not in output.out + output.err
    assert json.loads(output.out)['status'] == expected


def test_dispatch_success_and_no_config_never_open_sqlite(monkeypatch, capsys):
    import argparse
    from hermes_cli import aurora_kanban, control_plane, kanban
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest='command'))
    args = parser.parse_args(['kanban', 'origin-bind', '--request-file', '-', '--json'])
    client = Mock()
    result = receipt(request())
    client._request.return_value = result
    monkeypatch.setattr(kanban.kb, 'init_db', Mock(side_effect=AssertionError('SQLite forbidden')))
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: True)
    monkeypatch.setattr(aurora_kanban, 'AuroraKanbanClient', lambda **kwargs: client)
    monkeypatch.setattr(receiver, 'get_active_profile_name', lambda: 'default')
    monkeypatch.setattr(receiver, 'get_secret_str', lambda key: 'secret')
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(request())))
    assert kanban.kanban_command(args) == 0
    assert json.loads(capsys.readouterr().out) == result
    monkeypatch.setattr(aurora_kanban, 'is_enabled', lambda: False)
    monkeypatch.setattr(control_plane, 'configured_url', lambda: '')
    assert kanban.kanban_command(args) == 2
    from agent.delegation_context import delegated_child_context
    with delegated_child_context():
        assert kanban.kanban_command(args) != 0

def test_managed_launcher_actual_cli_http_and_replay(tmp_path):
    import os
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    from hermes_cli._launchers import runtime_command

    calls = []
    result = receipt(request())

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, body, self.headers.get('X-Hermes-Publisher-Token')))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'hermes'
    home.mkdir()
    env = dict(os.environ, HERMES_HOME=str(home),
               HERMES_CONTROL_PLANE_URL=f'http://127.0.0.1:{server.server_port}',
               HERMES_CP_CARD_PUBLISHER_TOKEN='origin-secret',
               HERMES_DISABLE_LAZY_INSTALLS='1')
    env.pop('HERMES_DELEGATED_CHILD_CONTEXT', None)
    command = runtime_command(root, ['-p', 'default', 'kanban', 'origin-bind',
                                     '--request-file', '-', '--json'],
                              python=sys.executable, home=home)
    try:
        for _ in range(2):
            run = subprocess.run(command, input=json.dumps(request()), text=True,
                                 capture_output=True, env=env, cwd=root, timeout=60, check=False)
            assert run.returncode == 0, run.stderr + run.stdout
            assert json.loads(run.stdout) == result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert calls == [('/v1/origins/accept', {'request': request()}, 'origin-secret')] * 2
    assert not list(home.rglob('*.db'))


def test_delegated_process_marker_refuses(monkeypatch):
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, 'fenced-board')
    client = Mock()
    with pytest.raises(ValueError, match='origin_delegated_mutation_forbidden'):
        receiver.receive(request(), client, profile='default', publisher_token='secret')
    client._request.assert_not_called()
