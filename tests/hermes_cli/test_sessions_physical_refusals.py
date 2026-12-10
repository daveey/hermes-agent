"""Flat dashboard reads retain physical transport failures, never invent emptiness."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli.web_routers import sessions
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.catalog_listing import CatalogListing
from persistence.aurora.coordination_cp.catalog_picker import CatalogPicker
from persistence.aurora.coordination_cp.catalog_runtime import RuntimeCatalog
from persistence.conversation.sessions import SessionQuery
from persistence.core.errors import AuthorityRefusal, PermanentStoreError
from persistence.core.health import StorageState
from tests.persistence.aurora import test_catalog_listing_physical as listing

cp = listing.cp
loopback_only = listing.loopback_only


@pytest.mark.parametrize('reader', ['list', 'summary', 'picker', 'runtime'])
@pytest.mark.parametrize('reason', ['storage_unavailable', 'permission_denied', 'ownership_conflict', 'stale_epoch'])
def test_public_catalogue_preserves_transport_refusal(cp, reader, reason):
    cp.paths = {listing.PATH, listing.PATH.replace('/read', '/runtime-read')}
    cp.reply = 409, dict(detail=dict(reason=reason, field='owner', detail='fixture refusal'))
    operations = {
        'list': lambda: AuroraSessions(cp.ctx).list_sessions(SessionQuery()),
        'summary': lambda: AuroraSessions(cp.ctx).summary('old'),
        'picker': lambda: CatalogPicker(cp.ctx),
        'runtime': lambda: RuntimeCatalog(cp.ctx),
    }
    with pytest.raises(AuthorityRefusal) as caught:
        operations[reader]()
    assert caught.value.reason == reason
    assert caught.value.field == 'owner'
    assert caught.value.detail == 'fixture refusal'
    from hermes_cli.control_plane import ControlPlaneError
    assert isinstance(caught.value.__cause__, ControlPlaneError)
    assert len(cp.requests) == 1
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.fixture
def flat(cp, monkeypatch):
    repo = AuroraSessions(cp.ctx)
    # Listing and counting share the real physical observation and transport.
    state = SimpleNamespace(closed=0, total=0)

    def close():
        state.closed += 1

    store = SimpleNamespace(sessions=repo, close=close)
    monkeypatch.setattr(sessions, '_open_session_db_for_profile', lambda *a, **k: store)
    monkeypatch.setattr(sessions, '_session_db_path_for_profile', lambda *a: cp.ctx.scope.profile_dir / 'state.db')
    monkeypatch.setattr(sessions, 'subagent_listing_scope', lambda *a, **k: (False, []))
    monkeypatch.setattr(sessions, '_cron_default_profile', lambda: 'default')
    monkeypatch.setattr(sessions, 'stamp_automated', lambda *a: None)
    monkeypatch.setattr(sessions, 'storage_health', lambda *a: SimpleNamespace(storage_state=lambda: StorageState.OK))
    app = FastAPI()
    app.include_router(sessions.list_router)
    with TestClient(app) as client:
        state.client = client
        yield state


def test_flat_budget_exhaustion_is_retryable(flat, monkeypatch):
    from hermes_cli import web_server_sessions
    from persistence.core.errors import StoreUnavailable

    def exhausted(*args, **kwargs):
        raise StoreUnavailable('browse deadline exhausted')

    monkeypatch.setattr(web_server_sessions, '_session_page', exhausted)
    response = flat.client.get('/api/sessions?limit=100')
    assert response.status_code == 503
    assert 'retry' in response.json()['detail'].lower()
    assert flat.closed == 1


@pytest.mark.parametrize('empty', [False, True])
def test_flat_physical_success_is_distinct_from_unavailable(cp, flat, empty):
    with listing.database('normal') as conn:
        if empty:
            conn.execute('DELETE FROM messages')
            conn.execute('DELETE FROM sessions')
        cp.value = listing.wire(conn)
    flat.total = len(cp.value['source']['transcript']['original']['sessions'])
    response = flat.client.get('/api/sessions?limit=100')
    assert response.status_code == 200
    assert response.json()['total'] == flat.total
    assert len(response.json()['sessions']) == flat.total
    assert flat.closed == 1
    from tests.persistence.aurora.listing_wire import METADATA_PATH, PATH
    assert len(cp.requests) == (2 if empty else 8)
    assert [path for path, _ in cp.requests].count(METADATA_PATH) == 1
    assert all(path == METADATA_PATH or path.startswith(PATH) for path, _ in cp.requests)
    selected = {row['id'] for row in response.json()['sessions']}
    assert all(body['session_id'] in selected for path, body in cp.requests
               if path.endswith(('/record/read', '/messages/page')))


@pytest.mark.parametrize('status,reason,expected', [
    (409, 'storage_unavailable', 503),
    (403, 'storage_unavailable', 500),
    (409, 'permission_denied', 500),
    (409, 'ownership_conflict', 500),
    (409, 'stale_epoch', 500),
])
def test_flat_physical_refusals_are_not_empty_or_retried(cp, flat, status, reason, expected):
    cp.reply = status, dict(detail=dict(reason=reason))
    response = flat.client.get('/api/sessions?limit=100')
    assert response.status_code == expected
    if expected == 503:
        assert response.json() == {'detail': {'reason': 'storage_unavailable'}}
    assert 'sessions' not in response.json()
    assert flat.closed == 1
    assert len(cp.requests) == 1
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('damage', ['envelope', 'row', 'clock'])
def test_malformed_source_remains_permanent_and_http500(cp, flat, damage):
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    def corrupt(value):
        # Normal listings no longer consume the owner-wide coherent cut.
        # Damage the actual bounded HTTP response, not an unused fixture cut.
        if damage == 'envelope':
            value.pop('version')
        elif damage == 'row':
            value['sessions'][0]['session']['id'] = ['integer', '01']
        else:
            value['sessions'][0]['activity']['trusted_message_at'] = ['real', 'nan']
    cp.damage = corrupt
    with pytest.raises(PermanentStoreError):
        CatalogListing(cp.ctx)
    response = flat.client.get('/api/sessions?limit=100')
    assert response.status_code == 500
    assert 'sessions' not in response.json()
    assert len(cp.requests) == 2  # One explicit reader call, then one route call.
    assert flat.closed == 1


@pytest.mark.parametrize('damage', ['envelope', 'row', 'clock'])
def test_coherent_runtime_cut_still_rejects_original_damage(cp, damage):
    from persistence.aurora.coordination_cp.catalog_listing import _cut
    runtime_path = listing.PATH.replace('/read', '/runtime-read')
    cp.paths = {runtime_path}
    with listing.database('normal') as conn:
        cp.value = listing.wire(conn)
    cp.value['source']['admissions'] = {}
    if damage == 'envelope':
        cp.value.pop('revisions')
    elif damage == 'row':
        cp.value['source']['ledger']['delegations'] = [{}]
    else:
        cp.value['revisions']['metadata'] = -1
    cp.value['cut'] = listing._digest(cp.value['source'])
    with pytest.raises(PermanentStoreError):
        _cut(cp.ctx, runtime=True)
    assert [path for path, _ in cp.requests] == [runtime_path]


def test_reason_attribute_without_authority_type_is_not_unavailable(cp, flat, monkeypatch):
    error = PermanentStoreError('malformed source')
    error.reason = 'storage_unavailable'

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(AuroraSessions, 'list_sessions_with_count', refuse)
    response = flat.client.get('/api/sessions?limit=100')
    assert response.status_code == 500
    assert flat.closed == 1
    assert cp.requests == []
