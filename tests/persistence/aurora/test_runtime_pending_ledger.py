"""Public physical pending-ledger read over a single authenticated CP operation."""
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PermanentStoreError, PersistenceError
from tests.persistence.aurora import test_cp_pure_transactions as pure

isolated_cp = pure.isolated_cp


@pytest.fixture
def cp():
    state = SimpleNamespace(status=200, reply={'pending_status': None}, requests=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state.requests.append((self.path, body, self.headers.get('Authorization')))
            raw = json.dumps(state.reply).encode()
            self.send_response(state.status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='owned-fixture'))
    state.ctx = Context(state.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed-label'),
                        False, coordination_owner=Owner('a'*32, '/fixture'))
    state.runtime = AuroraRuntime(state.ctx)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)
        state.transport.close()


@pytest.mark.parametrize('status', [None, 'queued', 'started', 'unknown', 'registered', 'running'])
@pytest.mark.parametrize('read_only', [False, True])
def test_real_public_read_uses_one_owner_bound_operation(cp, status, read_only):
    cp.reply = {'pending_status': status}
    ctx = Context(cp.transport, cp.ctx.scope, read_only, coordination_owner=cp.ctx.coordination_owner)
    try:
        observed = {'value': AuroraRuntime(ctx).pending_ledger_status('logical-id')}
    except PersistenceError as exc:
        observed = {'error': type(exc).__name__}
    assert observed == {'value': status}
    assert cp.requests == [('/v1/coordination/runtime/sessions/pending-ledger', {
        'install_id': 'a'*32, 'profile_home': '/fixture', 'session_id': 'logical-id'}, 'Bearer owned-fixture')]


@pytest.mark.parametrize('reply', [None, [], {}, {'pending_status': 'terminal'}, {'pending_status': ''},
    {'pending_status': True}, {'pending_status': 1}, {'pending_status': []}, {'pending_status': {}},
    {'pending_status': 'future-status'}, {'pending_status': None, 'extra': 'ignored?'}])
def test_malformed_or_terminal_status_never_becomes_empty(cp, reply):
    cp.reply = reply
    try:
        observed = {'value': cp.runtime.pending_ledger_status('sid')}
    except PermanentStoreError:
        observed = {'error': 'invalid observation'}
    assert observed == {'error': 'invalid observation'}
    assert len(cp.requests) == 1


@pytest.mark.parametrize('http,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'),
    (409, 'revision_conflict'), (503, 'storage_unavailable')])
def test_readiness_owner_and_transport_errors_are_not_empty_or_retried(cp, http, reason):
    cp.status, cp.reply = http, {'detail': {'reason': reason}}
    try:
        observed = {'value': cp.runtime.pending_ledger_status('sid')}
    except PersistenceError:
        observed = {'error': 'refused'}
    assert observed == {'error': 'refused'}
    assert len(cp.requests) == 1


def test_two_reads_are_fresh_not_a_cached_empty(cp):
    try:
        observed = {'value': cp.runtime.pending_ledger_status('sid')}
    except PersistenceError as exc:
        observed = {'error': type(exc).__name__}
    assert observed == {'value': None}
    cp.reply = {'pending_status': 'registered'}
    assert cp.runtime.pending_ledger_status('sid') == 'registered'
    assert len(cp.requests) == 2


def test_physical_dead_cp_touches_no_sqlite_path(tmp_path, monkeypatch):
    called = []
    def veto(*args, **kwargs):
        called.append(args)
        pytest.fail('SQLite forbidden including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    transport = AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4', token='fixture', timeout=0.2))
    try:
        ctx = Context(transport, ProfileScope(profile_dir=tmp_path, name='default'), False,
                      coordination_owner=Owner('a'*32, str(tmp_path)))
        before = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob('*'))
        with pytest.raises(PersistenceError):
            AuroraRuntime(ctx).pending_ledger_status('sid')
        assert called == []
        assert sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob('*')) == before
    finally:
        transport.close()


def test_closed_transport_cannot_read_or_fall_back(cp):
    cp.transport.close()
    with pytest.raises(PersistenceError):
        cp.runtime.pending_ledger_status('sid')
    assert cp.requests == []


def test_physical_helper_requires_existing_owner_before_http(cp):
    from persistence.aurora._runtime_physical import pending_ledger_status
    ctx = Context(cp.transport, cp.ctx.scope, False)
    with pytest.raises(PermanentStoreError):
        pending_ledger_status(ctx, 'sid')
    assert cp.requests == []
