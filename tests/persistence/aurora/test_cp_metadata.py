"""Public ordinary metadata uses existing single-domain CP API only."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.metadata import CPMetadata
from persistence.aurora.coordination_cp.transaction import CoordinationClient, Owner
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_cp_pure_transactions as pure

isolated_cp = pure.isolated_cp


@pytest.fixture
def cp():
    state = SimpleNamespace(entries={}, requests=[], ready=True, reply=None)
    owner = Owner('a'*32, '/fixture')
    state.owner = owner

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):
            self.handle_request()

        def do_PUT(self):
            self.handle_request()

        def do_POST(self):
            self.handle_request()

        def handle_request(self):
            target = urlsplit(self.path)
            payload = ({k: v[0] for k, v in parse_qs(target.query).items()} if self.command == 'GET'
                       else json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            state.requests.append((self.command, target.path, dict(payload)))
            assert self.headers['Authorization'] == 'Bearer owned-fixture'
            assert target.path.startswith('/v1/coordination/state-meta')
            if any(payload.pop(k) != v for k, v in state.owner.wire().items()) or not state.ready:
                status, response = 409, {'detail': {'reason': 'storage_unavailable'}}
            else:
                status = 200
                if target.path.endswith('/prefix'):
                    fold = lambda s: s.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
                    response = {'entries': [{'key': k, 'value': v} for k, v in state.entries.items()
                                            if fold(k).startswith(fold(payload['prefix']))]}
                elif self.command == 'GET':
                    response = {'value': state.entries.get(payload['key'])}
                elif self.command == 'PUT':
                    state.entries[payload['key']] = payload['value']
                    response = {'ok': True}
                else:
                    replaced = payload['key'] in state.entries and state.entries[payload['key']] == payload['expected']
                    if replaced:
                        state.entries[payload['key']] = payload['value']
                    response = {'replaced': replaced}
            if state.reply is not None:
                status, response = state.reply
            if status == 0:
                self.close_connection = True
                self.connection.close()
                return
            encoded = json.dumps(response).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
    thread.start()
    state.transport = AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}', token='owned-fixture'))
    state.client = CoordinationClient(state.transport, owner)
    state.meta = CPMetadata(state.client, read_only=False)
    try:
        yield state
    finally:
        state.meta.close()
        state.transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_all_verbs_owner_literal_json_text_prefix_order_and_no_other_domain(cp):
    m = cp.meta
    assert m.get('absent') is None
    assert not m.replace('absent', 'old', 'new')
    m.set('P_%\\A', '"literal JSON TEXT"')
    m.set('p_%\\z', '{malformed JSON 🌊')
    m.set('pXother', 'not a match')
    m.set('Ä', 'upper')
    m.set('ä', 'lower')
    m.set('P_%\\A', 'updated')
    assert [(r.key, r.value) for r in m.list_prefix('p_%\\')] == [('P_%\\A', 'updated'), ('p_%\\z', '{malformed JSON 🌊')]
    assert [(r.key, r.value) for r in m.list_prefix('Ä')] == [('Ä', 'upper')]
    assert not m.replace('P_%\\A', 'wrong', 'new')
    assert m.replace('P_%\\A', 'updated', 'new')
    assert m.get('P_%\\A') == 'new'
    assert {path for _, path, _ in cp.requests} == {'/v1/coordination/state-meta', '/v1/coordination/state-meta/replace', '/v1/coordination/state-meta/prefix'}
    assert all(body['install_id'] == 'a'*32 and body['profile_home'] == '/fixture' for _, _, body in cp.requests)


VERBS = [lambda m: m.get('x'), lambda m: m.set('x', 'v'), lambda m: m.replace('x', 'old', 'new'), lambda m: m.list_prefix('x')]


@pytest.mark.parametrize('verb', VERBS)
def test_closed_handle_never_dispatches(cp, verb):
    cp.meta.close()
    with pytest.raises(StoreUnavailable):
        verb(cp.meta)
    assert cp.requests == []


@pytest.mark.parametrize('verb', VERBS)
def test_unprovisioned_refuses_not_empty(cp, verb):
    cp.ready = False
    with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
        verb(cp.meta)
    assert len(cp.requests) == 1


@pytest.mark.parametrize('verb', VERBS)
def test_owner_is_exact_not_profile_label(cp, verb):
    other = CPMetadata(CoordinationClient(cp.transport, Owner('b'*32, '/other')), read_only=False)
    with pytest.raises(AuthorityRefusal):
        verb(other)
    assert len(cp.requests) == 1


@pytest.mark.parametrize('verb', VERBS[1:3])
def test_read_only_write_refuses_without_request(cp, verb):
    m = CPMetadata(cp.client, read_only=True)
    with pytest.raises(PermanentStoreError):
        verb(m)
    assert cp.requests == []
    assert m.get('absent') is None


@pytest.mark.parametrize('status,payload', [(0, None), (503, {}), (409, {'detail': {'reason':'revision_conflict'}}),
    (200, {}), (200, {'ok':1}), (200, {'replaced':1}), (200, {'ok':True, 'extra':True})])
@pytest.mark.parametrize('verb', VERBS[1:3])
def test_unknown_write_never_replays(cp, status, payload, verb):
    cp.reply = status, payload
    with pytest.raises(PersistenceError):
        verb(cp.meta)
    assert len(cp.requests) == 1


@pytest.mark.parametrize('payload', [{'value':5}, {'value':None,'extra':1}, {}, []])
def test_malformed_read_reply_refuses(cp, payload):
    cp.reply = 200, payload
    with pytest.raises(PersistenceError):
        cp.meta.get('x')


@pytest.mark.parametrize('entries', [None, [1], [{'key':'x','value':None}], [{'key':'','value':'x'}],
    [{'key':'x','value':'a'}, {'key':'x','value':'b'}], [{'key':'x','value':'a','extra':1}]])
def test_malformed_prefix_reply_refuses(cp, entries):
    cp.reply = 200, {'entries':entries}
    with pytest.raises(PersistenceError):
        cp.meta.list_prefix('x')


@pytest.mark.parametrize('kind', ['goal', 'loop', 'heartbeat'])
def test_assembled_automation_metadata_survives_reopen(cp, tmp_path, monkeypatch, kind):
    import sqlite3

    from persistence import ProfileScope
    from persistence.aurora import AuroraBackend

    def veto(*args, **kwargs):
        pytest.fail('Automation metadata touched SQLite')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', veto)

    # Provision the fixture for an existing install, without mocking owner resolution.
    (tmp_path / 'install_id').write_text('a'*32, encoding='utf-8')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    cp.owner = Owner('a'*32, str(tmp_path))
    scope = ProfileScope(tmp_path, 'default')
    from gateway.session_viewer_automation import invoke
    from hermes_cli import goals
    from hermes_cli.heartbeat import store_has_active_heartbeat

    key = kind + ':standing-session'
    backend = AuroraBackend(transport=cp.transport)
    try:
        store = backend.open(scope)
        monkeypatch.setattr(goals, '_get_session_db', lambda: store)
        assert store.state_meta.get(key) is None
        args = ['standing instruction', 60] if kind == 'heartbeat' else ['standing instruction']
        result = invoke(SimpleNamespace(), kind, 'standing-session', 'set', args, {})
        assert 'error' not in result
        saved = result['state']
        assert store.state_meta.get(key) == saved
        assert [(r.key, r.value) for r in store.state_meta.list_prefix(kind + ':')] == [(key, saved)]
        if kind == 'heartbeat':
            assert store_has_active_heartbeat(store)
        # Same label, different physical profile: no inherited authority or empty success.
        foreign = backend.open(ProfileScope(tmp_path / 'profiles' / 'foreign', 'default'))
        with pytest.raises(AuthorityRefusal):
            foreign.state_meta.get(key)
        with pytest.raises(AuthorityRefusal):
            foreign.state_meta.set(key, 'foreign')
        assert store.state_meta.get(key) == saved
    finally:
        backend.close()
    # A fresh repository and manager, not cached state, must recover the saved value.
    transport = AuroraTransport(client=cp.transport._client)
    reopened = AuroraBackend(transport=transport)
    try:
        recovered = reopened.open(scope)
        monkeypatch.setattr(goals, '_get_session_db', lambda: recovered)
        assert invoke(SimpleNamespace(), kind, 'standing-session', 'state', [], {})['state'] == saved
    finally:
        reopened.close()


def test_dead_cp_no_local_path(tmp_path):
    transport = AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4', token='fixture'))
    m = CPMetadata(CoordinationClient(transport, Owner('a'*32, str(tmp_path))), read_only=False)
    before = set(tmp_path.rglob('*'))
    with pytest.raises(StoreUnavailable):
        m.set('x', 'v')
    assert set(tmp_path.rglob('*')) == before
