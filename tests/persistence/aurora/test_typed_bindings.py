"""Public primary bindings and gateway routes use typed state APIs."""
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport
from persistence.authority.bindings import NewApiBinding
from persistence.core.errors import AuthorityRefusal


class CP:
    def __init__(self):
        self.calls, self.sessions, self.bindings = [], {}, {}

    def request(self, method, path, *, query=None, body=None):
        self.calls.append((method, path, deepcopy(query), deepcopy(body)))
        if path == '/v1/runtime/epochs/latest':
            return {'epoch': 7}
        if path == '/v1/state/bindings':
            return {'items': list(deepcopy(self.bindings).values()), 'next_cursor': None}
        sid = path.rsplit('/', 1)[-1]
        if path.startswith('/v1/state/bindings/'):
            if method == 'PUT':
                self.bindings[sid] = {'binding_id': sid, **deepcopy(body)}
            if sid not in self.bindings:
                raise ControlPlaneError('missing', status=404)
            return deepcopy(self.bindings[sid])
        if method == 'PUT' and path.endswith('/ensure'):
            sid = path.split('/')[-2]
            self.sessions.setdefault(sid, {'id': sid, **deepcopy(body)})
            return {'session': deepcopy(self.sessions[sid])}
        if method == 'GET' and path.startswith('/v1/sessions/'):
            if sid not in self.sessions:
                raise ControlPlaneError('missing', status=404)
            return {'session': deepcopy(self.sessions[sid])}
        raise AssertionError(f'Unexpected endpoint {method} {path}')


@pytest.fixture
def bound(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    cp = CP()
    backend = AuroraBackend(transport=AuroraTransport(client=cp))
    try:
        yield cp, backend.open(ProfileScope(tmp_path, 'default'))
    finally:
        backend.close()


def binding(sid='session', declared='conversation'):
    at = datetime.now(UTC).isoformat()
    entry = {'session_id': sid, 'created_at': at, 'updated_at': at}
    return NewApiBinding(session_id=sid, route='api:conversation', storage_source='api_server', title=None,
        declared_key=declared, caller_key=None, origin={'user_id': 'owner'}, entry=entry,
        receipt={'profile_id': 'profile', 'session_id': sid, 'route': 'api:conversation',
                 'entry': entry, 'declared_key': declared}, started_at=1.0)


def test_primary_api_binding_materializes_and_restores_through_typed_routes(bound):
    cp, store = bound
    store.bindings.bind_api(epoch=7, binding=binding())
    saved = store.bindings.api_binding('session')
    assert saved.session_id == 'session'
    assert store.bindings.declared_session('conversation') == 'session'
    assert 'api:conversation' in store.routing.load_routing_entries()
    assert cp.sessions['session']['install_id'] == 'a' * 32
    assert all('/coordination/' not in path for _, path, _, _ in cp.calls)


def test_stale_epoch_refuses_before_any_binding_write(bound):
    cp, store = bound
    with pytest.raises(AuthorityRefusal, match='stale_epoch'):
        store.bindings.bind_api(epoch=6, binding=binding())
    assert all(method == 'GET' for method, *_ in cp.calls)


def test_declared_conversation_cannot_be_rebound_to_another_session(bound):
    cp, store = bound
    store.bindings.bind_api(epoch=7, binding=binding())
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        store.bindings.bind_api(epoch=7, binding=binding(sid='other'))
    assert 'other' not in cp.sessions


def test_explicit_binding_retry_repairs_missing_route(bound):
    cp, store = bound
    spec = binding()
    store.bindings.bind_api(epoch=7, binding=spec)
    for key in list(cp.bindings):
        if key.startswith('route-'):
            del cp.bindings[key]
    store.bindings.bind_api(epoch=7, binding=spec)
    assert 'api:conversation' in store.routing.load_routing_entries()


def test_a_new_api_session_reads_back_as_the_one_its_binding_names(bound):
    """``restore_api_session`` compares these right after the bind; without ``chat_id`` every new API turn got a 409."""
    _, store = bound
    origin = {'platform': 'api_server', 'user_id': 'api', 'chat_id': 'session', 'chat_type': 'dm'}
    store.bindings.bind_api(epoch=7, binding=replace(binding(), origin=origin))
    row = store.sessions.get('session')
    assert (row.session_key, row.chat_id, row.user_id) == ('api:conversation', 'session', 'api')
    assert row.chat_type == 'dm'
