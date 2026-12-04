"""Gateway -> AuroraMessages -> transport wire; no database/provider access.

CP's disposable-PG suite injects a ControlPlaneClient at the same seam to
exercise these routes with the actual CP materializer and complete-run events.
"""
from contextlib import contextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.aurora._transport import AuroraTransport
from persistence.core.context import ProfileScope
from persistence.core.errors import PermanentStoreError, SessionRowMissing
from persistence.core.identity import SessionId


class WireClient:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.reply = None

    def request(self, method, path, *, query, body):
        self.calls.append((method, path, query, body))
        if self.failure:
            raise self.failure
        if self.reply is not None:
            return self.reply
        if method == 'POST':
            return dict(session_id='owner', profile_name='default', cursors={'owner': 17}, materialized_count=1)
        return dict(session_id='owner', profile_name='default', notices=[{
            'event_id': 17, 'delivery_id': 3, 'session_id': 'owner',
            'event_kind': 'card.completed', 'payload': {'card_id': 'card'},
        }], has_more=False, next_delivery_id=3)


def messages(home, wire, *, read_only=False, profile='default'):
    return AuroraMessages(Context(AuroraTransport(client=wire), ProfileScope(home, profile), read_only))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from hermes_cli import web_server
    from hermes_cli.web_routers import session_notices, sessions

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(web_server, '_SESSION_TOKEN', 'notice-fixture-token')
    wire = WireClient()

    @contextmanager
    def open_store(scope, **kwargs):
        assert scope.profile_dir == tmp_path
        assert scope.name == 'default'
        yield SimpleNamespace(messages=messages(tmp_path, wire))

    @contextmanager
    def open_reader(home):
        assert home == tmp_path
        yield SimpleNamespace(messages=messages(tmp_path, wire, read_only=True))

    monkeypatch.setattr(session_notices, 'open_persistence', open_store)
    monkeypatch.setattr(session_notices, 'open_persistence_reader', open_reader)
    app = FastAPI()
    app.state.auth_required = False
    app.include_router(sessions.manage_router)
    with TestClient(app) as client:
        yield client, wire


def test_authenticated_gateway_calls_exact_adapter_methods(gateway):
    client, wire = gateway
    headers = {'Authorization': 'Bearer notice-fixture-token'}
    for method, path, kwargs in (
        ('post', '/api/sessions/owner/notices/receive', {'json': {}}),
        ('get', '/api/sessions/owner/notices', {}),
    ):
        assert getattr(client, method)(path, **kwargs).status_code == 401
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 200, response.text
        assert response.json()['session_id'] == 'owner'
        assert response.json()['profile_name'] == 'default'
    assert wire.calls == [
        ('POST', '/v1/sessions/owner/notices/receive', {}, {
            'profile_name': 'default', 'include_lineage': True, 'limit': 200}),
        ('GET', '/v1/sessions/owner/notices', {
            'profile_name': 'default', 'include_lineage': True, 'limit': 200, 'after_delivery_id': 0}, None),
    ]


@pytest.mark.parametrize('field', ['ack', 'after_id', 'cursor', 'consumer', 'consumer_id', 'bootstrap',
                                  'history_cutoff', 'cutoff', 'profile_name', 'profile'])
def test_caller_cannot_control_receiving_authority(gateway, field):
    client, wire = gateway
    headers = {'Authorization': 'Bearer notice-fixture-token'}
    assert client.post('/api/sessions/owner/notices/receive', json={field: 'x'}, headers=headers).status_code == 422
    if field != 'profile':
        assert client.get(f'/api/sessions/owner/notices?{field}=x', headers=headers).status_code == 422
        assert client.post(f'/api/sessions/owner/notices/receive?{field}=x', json={}, headers=headers).status_code == 422
    assert not wire.calls


def test_scope_mismatch_and_duplicate_selector_fail_before_cp(gateway):
    client, wire = gateway
    headers = {'Authorization': 'Bearer notice-fixture-token'}
    for query in ('profile=other', 'profile=default&profile=other', 'profile=default&profile=default', 'limit=2&limit=3'):
        assert client.get('/api/sessions/owner/notices?' + query, headers=headers).status_code in (403, 422)
    assert not wire.calls


@pytest.mark.parametrize('limit', [0, 1001, True, '10', 1.5])
def test_receive_limit_strict_bounds(gateway, limit):
    client, wire = gateway
    result = client.post('/api/sessions/owner/notices/receive', json={'limit': limit},
                         headers={'Authorization': 'Bearer notice-fixture-token'})
    assert result.status_code == 422
    assert not wire.calls


@pytest.mark.parametrize(('status', 'detail', 'expected'), [
    (409, {'detail': {'code': 'notice_receiver_not_enrolled', 'detail': 'explicit enrollment required'}}, 409),
    (409, {'detail': {'reason': 'notice_receiver_not_enrolled', 'detail': 'explicit enrollment required'}}, 409),
    (403, {'detail': 'wrong profile'}, 403),
    (404, {'detail': 'missing'}, 404),
    (500, {'detail': 'storage failed'}, 503),
])
def test_cp_errors_propagate_no_empty_feed(gateway, status, detail, expected):
    client, wire = gateway
    wire.failure = ControlPlaneError('fixture', status=status, detail=detail)
    for method, path, kwargs in (
        ('post', '/api/sessions/owner/notices/receive', {'json': {}}),
        ('get', '/api/sessions/owner/notices', {}),
    ):
        response = getattr(client, method)(path, headers={'Authorization': 'Bearer notice-fixture-token'}, **kwargs)
        assert response.status_code == expected, response.text
        assert 'notices' not in response.json()
        if status == 409:
            assert response.json()['detail']['code'] == 'notice_receiver_not_enrolled'


def test_readonly_handle_cannot_materialize(tmp_path):
    wire = WireClient()
    with pytest.raises(PermanentStoreError, match='read-only'):
        messages(tmp_path, wire, read_only=True).receive_session_notices(SessionId('owner'))
    assert not wire.calls


@pytest.mark.parametrize('reply', [None, {}, {'session_id': 'foreign', 'profile_name': 'default'},
                                     {'session_id': 'owner', 'profile_name': 'foreign'}])
def test_adapter_rejects_empty_or_mismatched_reply(tmp_path, reply):
    wire = WireClient()
    wire.reply = reply if reply is not None else []
    for method in ('receive_session_notices', 'session_notices'):
        with pytest.raises(PermanentStoreError):
            getattr(messages(tmp_path, wire), method)(SessionId('owner'))


def test_exact_session_not_prefix_or_resume_target(tmp_path):
    wire = WireClient()
    wire.failure = ControlPlaneError('missing', status=404)
    with pytest.raises(SessionRowMissing):
        messages(tmp_path, wire).receive_session_notices(SessionId('prefix'))
    assert wire.calls[0][1] == '/v1/sessions/prefix/notices/receive'


def test_scope_and_delivery_pagination_forwarded(tmp_path):
    wire = WireClient()
    wire.reply = dict(session_id='owner', profile_name='default', notices=[], has_more=False, next_delivery_id=37)
    result = messages(tmp_path, wire).session_notices(SessionId('owner'), include_lineage=False,
                                                   limit=1000, after_delivery_id=37)
    assert result['next_delivery_id'] == 37
    assert wire.calls[0][2] == dict(profile_name='default', include_lineage=False, limit=1000, after_delivery_id=37)


def test_unenrolled_409_is_cached_on_receive_endpoint(gateway):
    client, wire = gateway
    wire.failure = ControlPlaneError(
        'fixture', status=409, detail={'detail': {'code': 'notice_receiver_not_enrolled', 'detail': 'unenrolled'}},
    )
    headers = {'Authorization': 'Bearer notice-fixture-token'}
    r1 = client.post('/api/sessions/unenrolled_sid/notices/receive', json={}, headers=headers)
    r2 = client.post('/api/sessions/unenrolled_sid/notices/receive', json={}, headers=headers)
    assert r1.status_code == 409 and r2.status_code == 409
    assert r1.json()['detail']['code'] == 'notice_receiver_not_enrolled'
    assert r2.json()['detail']['code'] == 'notice_receiver_not_enrolled'
    assert len(wire.calls) == 1


@pytest.mark.parametrize('kind', ['card.archived', 'card.superseded'])
def test_external_lifecycle_rows_survive_the_production_adapter(tmp_path, kind):
    wire = WireClient()
    wire.reply = dict(session_id='owner', profile_name='default', notices=[{
        'event_id': 17, 'delivery_id': 3, 'session_id': 'owner', 'event_kind': kind,
        'payload': {'actor': 'other-profile', 'comment': 'Superseded', 'linked_prs': ['example/new#12']},
    }], has_more=False, next_delivery_id=3)
    assert messages(tmp_path, wire).session_notices(SessionId('owner')) == wire.reply


@pytest.mark.parametrize('malformed', [
    {'session_id': 'foreign'}, {'profile_name': 'foreign'}, {'has_more': 1},
    {'notices': [{'event_id': 1, 'event_kind': 'other', 'payload': {}, 'created_at': 'now'}]},
])
def test_lifecycle_context_rejects_foreign_or_malformed_reply(tmp_path, malformed):
    wire = WireClient()
    wire.reply = dict(session_id='owner', profile_name='default', notices=[], has_more=False) | malformed
    with pytest.raises(PermanentStoreError):
        messages(tmp_path, wire).lifecycle_notice_context(SessionId('owner'))
