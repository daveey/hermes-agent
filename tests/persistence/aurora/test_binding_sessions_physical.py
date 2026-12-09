"""Real public reserve adapter: owner-aware observation, epoch materialization, no SQLite."""
import copy
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._binding_sessions import BindingSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_cp_bindings as contracts

cp = contracts.cp
owned_graph = contracts.owned_graph


class Wire:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        assert self.replies, f'Unexpected HTTP request: {method} {path}'
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def veto(*args, **kwargs):
        raise AssertionError('No sqlite3.connect, not even :memory:')
    monkeypatch.setattr(sqlite3, 'connect', veto)


def adapter(tmp_path, replies, readonly=False):
    wire = Wire(replies)
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='profile-label'), readonly,
                  coordination_owner=Owner('a'*32, str(tmp_path)))
    obj = BindingSessions()
    obj._ctx = ctx
    return obj, wire


def test_physical_read_uses_exact_owner_not_profile_label(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': {'id': 's', 'profile_name': 'renamed-label'}}])
    assert obj._check_aurora_session_ownership('s') is True
    assert wire.calls == [('POST', '/v1/coordination/runtime/sessions/read', {
        'body': {'install_id': 'a'*32, 'profile_home': str(tmp_path), 'session_id': 's'}, 'query': {},
    })]


@pytest.mark.parametrize('reply', [None, {}, {'session': {}}, {'session': {'id': 'wrong'}},
    {'session': {'id': 's'}}, {'session': [], 'extra': 1}])
def test_malformed_physical_read_is_not_absence_or_adoption(tmp_path, reply):
    obj, wire = adapter(tmp_path, [reply])
    with pytest.raises(PermanentStoreError):
        obj._check_aurora_session_ownership('s')
    assert len(wire.calls) == 1


def test_explicit_missing_read_is_false(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}])
    assert obj._check_aurora_session_ownership('s') is False
    assert len(wire.calls) == 1


@pytest.mark.parametrize('committed', [False, True])
def test_public_reserve_retries_lost_put_reply_with_frozen_identity(cp, committed):
    class CreateKeepWire:
        def __init__(self):
            self.calls, self.row, self.publications = [], None, 0

        def request(self, method, path, **kw):
            self.calls.append((method, path, copy.deepcopy(kw)))
            if method == 'POST':
                return {'session': self.row}
            assert (method, path) == ('PUT', '/v1/sessions/' + binding.session_id)
            puts = [c for c in self.calls if c[0] == 'PUT']
            if self.row is None and (committed or len(puts) > 1):
                self.row = {'id': binding.session_id, 'profile_name': 'label'}
                self.publications += 1
            if len(puts) == 1:
                raise ControlPlaneError('PUT timed out') from TimeoutError('lost reply')
            return {'session': self.row}

    binding = contracts.spec()  # request-derived identity, not an RPC/draft UUID
    wire = CreateKeepWire()
    owner = Owner('a'*32, '/fixture')
    ctx = Context(AuroraTransport(wire), ProfileScope(Path('/fixture'), 'label'), False,
                  coordination_owner=owner)
    result = CPBindings(cp.transaction, ctx).reserve(epoch=1, binding=binding, owner=None)
    assert result.created and result.binding.session_id == binding.session_id
    assert result.binding.request_id == binding.request_id
    puts = [c for c in wire.calls if c[0] == 'PUT']
    assert len(puts) == 2 and puts[0] == puts[1]
    assert puts[0][2]['body']['physical_owner'] == {**owner.wire(), 'epoch': 1}
    assert wire.publications == cp.replaces == 1


@pytest.mark.parametrize('failure', [
    ControlPlaneError('timeout'),
    ControlPlaneError('stale', status=409, detail={'detail': {'reason': 'stale_epoch'}}),
    ControlPlaneError('foreign', status=409, detail={'detail': {'reason': 'owner_mismatch'}}),
    ControlPlaneError('PUT /v1/sessions/s: non-JSON response'),
])
def test_create_retry_is_bounded_and_does_not_retry_authority_or_bad_json(tmp_path, failure):
    timeout = ControlPlaneError('timeout')
    # Only the first timeout may authorize a second PUT; its failure must escape.
    obj, wire = adapter(tmp_path, [{'session': None}, timeout, failure])
    binding = contracts.spec('s')
    with pytest.raises(PersistenceError):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=1)
    assert [c[0] for c in wire.calls] == ['POST', 'PUT', 'PUT']


@pytest.mark.parametrize('failure', [
    ControlPlaneError('stale', status=409, detail={'detail': {'reason': 'stale_epoch'}}),
    ControlPlaneError('foreign', status=409, detail={'detail': {'reason': 'owner_mismatch'}}),
    ControlPlaneError('PUT /v1/sessions/s: non-JSON response'),
    ControlPlaneError('unavailable', status=503),
    StoreUnavailable('closed store, not a normalized transport failure'),
])
def test_non_transport_create_failure_never_retries(tmp_path, failure):
    obj, wire = adapter(tmp_path, [{'session': None}, failure])
    binding = contracts.spec('s')
    with pytest.raises(PersistenceError):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=1)
    assert [c[0] for c in wire.calls] == ['POST', 'PUT']


def test_new_materialization_carries_original_physical_epoch(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}, {'session': {'id': 's'}}])
    binding = contracts.spec('s')
    receipt = {'policy': binding.policy, 'principal_id': 'u', 'route': 'route'}
    assert obj._ensure_aurora_session(session_id='s', receipt=receipt, entry=binding.entry, epoch=7)
    method, path, kwargs = wire.calls[-1]
    assert (method, path) == ('PUT', '/v1/sessions/s')
    assert kwargs['body']['physical_owner'] == {'install_id': 'a'*32, 'profile_home': str(tmp_path), 'epoch': 7}
    assert kwargs['body']['profile_name'] == 'profile-label'


def test_committed_put_body_timeout_retries_through_real_http(tmp_path, monkeypatch):
    release = threading.Event()
    puts = []
    binding = contracts.spec()
    row = {'id': binding.session_id, 'profile_name': 'profile-label'}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def reply(self, value):
            raw = json.dumps(value).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.reply({'session': None})

        def do_PUT(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            puts.append((self.path, raw))
            assert self.path == '/v1/sessions/' + binding.session_id
            if len(puts) == 1:
                # Commit happened; headers arrived, but the response body was lost.
                # The second PUT releases this handler; no sleep/race timing.
                self.send_response(200)
                self.send_header('Content-Length', '100')
                self.end_headers()
                release.wait(5)
            else:
                release.set()
                self.reply({'session': row})

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv('HERMES_AURORA_CP_TOKEN', 'isolated-loopback-token')
    transport = AuroraTransport(base_url=f'http://127.0.0.1:{server.server_port}', timeout=0.2)
    obj = BindingSessions()
    obj._ctx = Context(transport, ProfileScope(tmp_path, 'profile-label'), False,
                       coordination_owner=Owner('a'*32, str(tmp_path)))
    try:
        assert obj._ensure_aurora_session(session_id=binding.session_id, receipt={'policy': binding.policy},
                                          entry=binding.entry, epoch=7)
        assert len(puts) == 2 and puts[0] == puts[1]
        assert json.loads(puts[0][1])['physical_owner']['epoch'] == 7
    finally:
        release.set()
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_physical_materialization_without_epoch_refuses_before_any_write(tmp_path):
    obj, wire = adapter(tmp_path, [{'session': None}])
    binding = contracts.spec('s')
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry)
    assert not any(c[0] == 'PUT' for c in wire.calls)


@pytest.mark.parametrize('status,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'), (503, None), (None, None)])
def test_dead_or_refused_cp_never_materializes_or_falls_back(tmp_path, status, reason):
    error = ControlPlaneError('refused', status=status, detail={'detail': {'reason': reason}} if reason else None)
    obj, wire = adapter(tmp_path, [error])
    with pytest.raises(PersistenceError):
        obj._check_aurora_session_ownership('s')
    assert len(wire.calls) == 1
    assert not list(tmp_path.rglob('*.db'))


def test_public_reserve_passes_epoch_and_preserves_single_graph_commit(cp, tmp_path):
    wire = Wire([{'session': None}, {'session': None}, {'session': {'id': 's'}}])
    owner = Owner('a'*32, '/fixture')
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=owner)
    repo = CPBindings(cp.transaction, ctx)
    result = repo.reserve(epoch=1, binding=contracts.spec('s'), owner=None)
    assert result.created and result.binding.session_id == 's'
    assert wire.calls[-1][2]['body'].get('physical_owner') == {**owner.wire(), 'epoch': 1}
    assert cp.replaces == 1


def test_foreign_public_reserve_refuses_before_graph_write(cp):
    before = copy.deepcopy(cp.snapshot)
    wire = Wire([ControlPlaneError('foreign', status=409, detail={'detail': {'reason': 'owner_mismatch'}})])
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=Owner('a'*32, '/fixture'))
    with pytest.raises(AuthorityRefusal):
        CPBindings(cp.transaction, ctx).reserve(epoch=1, binding=contracts.spec('s'), owner=None)
    assert cp.snapshot == before and not cp.replaces


def test_readonly_never_observes_or_writes(tmp_path):
    obj, wire = adapter(tmp_path, [], readonly=True)
    with pytest.raises(PermanentStoreError, match='read-only'):
        obj._check_aurora_session_ownership('s')
    assert wire.calls == []

@pytest.mark.parametrize('epoch', [None, True, 0, -1, 2**63, '1'])
def test_invalid_physical_epoch_never_observes_or_writes(tmp_path, epoch):
    obj, wire = adapter(tmp_path, [])
    binding = contracts.spec('s')
    with pytest.raises(AuthorityRefusal):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=epoch)
    assert wire.calls == []


@pytest.mark.parametrize('ack', [None, {}, {'session': None}, {'session': {'id': 'other'}}])
def test_unknown_materialization_ack_does_not_replay(tmp_path, ack):
    obj, wire = adapter(tmp_path, [{'session': None}, ack])
    binding = contracts.spec('s')
    with pytest.raises(PermanentStoreError):
        obj._ensure_aurora_session(session_id='s', receipt={'policy': binding.policy}, entry=binding.entry, epoch=1)
    assert [c[0] for c in wire.calls] == ['POST', 'PUT']


def test_graph_session_owner_mismatch_refuses_constructor(cp):
    wire = Wire([])
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=Path('/fixture'), name='label'), False,
                  coordination_owner=Owner('b'*32, '/fixture'))
    with pytest.raises(PermanentStoreError, match='different physical owners'):
        CPBindings(cp.transaction, ctx)
    assert not wire.calls and not cp.replaces

def test_actual_dead_cp_raises_without_any_sqlite_or_local_files(tmp_path, monkeypatch):
    # Explicit fixture authentication avoids unrelated cold config-home setup.
    # The transport/client and refused TCP connection remain real.
    monkeypatch.setenv('HERMES_AURORA_CP_TOKEN', 'isolated-dead-cp-token')
    transport = AuroraTransport(base_url='http://127.0.0.1:4', timeout=0.1)
    ctx = Context(transport, ProfileScope(profile_dir=tmp_path, name='label'), False,
                  coordination_owner=Owner('a'*32, str(tmp_path)))
    obj = BindingSessions()
    obj._ctx = ctx
    before = set(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            obj._check_aurora_session_ownership('s')
        assert set(tmp_path.rglob('*')) == before
    finally:
        transport.close()
