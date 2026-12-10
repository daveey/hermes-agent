"""Legacy label adapters retain their explicit protocol contract.

Production public construction is always physical; that path is covered by
physical_constructor and public_runtime_owner. Only these direct legacy fixtures
use label-only replies. Owned dispatch below still uses the public constructor
and vetoes both SQLite entrypoints.
"""
import sqlite3

import pytest

from persistence.aurora import AuroraBackend
from persistence.core.context import ProfileScope
from persistence.core.errors import PermanentStoreError, StoreUnavailable
from persistence.core.identity import SessionId
from tests.persistence.aurora.conftest import session_wire
from tests.persistence.aurora.legacy_wire import label_store


CASES = [
    ('lineage', 'compression_fallback_streak', (), {}, 0),
    ('lineage', 'compression_ineffective_count', (), {}, 0),
    ('lineage', 'compression_overload_streak', (), {}, 0),
    ('lineage', 'compression_recovery_deadline', (), {}, 0.0),
    ('lineage', 'set_compression_fallback_streak', (1,), {}, None),
    ('lineage', 'set_compression_ineffective_count', (1,), {}, None),
    ('lineage', 'set_compression_overload_streak', (1,), {}, None),
    ('lineage', 'set_compression_recovery_deadline', (1.0,), {}, None),
    ('lineage', 'increment_compression_overload_streak', (), {}, None),
    ('sessions', 'reopen_if_explicitly_closed', (), {'provenance': 'review'}, None),
    ('sessions', 'retire_undrained_queue_rows', (), {}, 0),
]


class SessionTransport:
    base_url = 'http://127.0.0.1:4'

    def __init__(self, row=None, error=None):
        self.row = row
        self.error = error
        self.requests = []

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        if self.error is not None:
            raise self.error
        if path.endswith('/compression-state'):
            return {'updated': self.row is not None}
        return {'session': self.row}

    def close(self):
        pass


@pytest.fixture(autouse=True)
def no_sqlite(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Public dispatch touched SQLite')

    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', forbidden)


@pytest.mark.parametrize('repository,method,args,kwargs,expected', CASES, ids=[case[1] for case in CASES])
def test_legacy_adapter_backend_keeps_supported_label_only_verbs(tmp_path, repository, method, args, kwargs, expected):
    transport = SessionTransport()
    backend = AuroraBackend(transport=transport)
    try:
        store = label_store(backend, ProfileScope(tmp_path, 'default'), read_only=backend._read_only)
        assert getattr(getattr(store, repository), method)(SessionId('missing'), *args, **kwargs) == expected
        assert all(not path.startswith('/v1/coordination/') for _, path, _ in transport.requests)
    finally:
        backend.close()


@pytest.mark.parametrize('repository,method,args,kwargs,expected', CASES, ids=[case[1] for case in CASES])
def test_owned_failure_never_switches_to_label_api(tmp_path, monkeypatch, repository, method, args, kwargs, expected, physical_owner_enabled):
    from persistence.aurora.coordination_cp import compression_counters, queue_retire, session_reopen

    if repository == 'lineage':
        module = compression_counters
        operation = 'read' if method.startswith('compression_') else 'change'
    else:
        module = session_reopen if method == 'reopen_if_explicitly_closed' else queue_retire
        operation = 'reopen' if method == 'reopen_if_explicitly_closed' else 'retire'
    original = getattr(module, operation)
    selected = []

    def observe(*call_args, **call_kwargs):
        selected.append((call_args, call_kwargs))
        return original(*call_args, **call_kwargs)

    monkeypatch.setattr(module, operation, observe)
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    error = StoreUnavailable('owned CP unavailable')
    transport = SessionTransport(error=error)
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(tmp_path, 'default'))
        repo = getattr(store, repository)

        with pytest.raises(StoreUnavailable) as caught:
            getattr(repo, method)(SessionId('existing'), *args, **kwargs)
        assert caught.value is error
        assert len(selected) == 1
        assert selected[0][0][0] is repo._ctx
        assert len(transport.requests) == 1
        assert transport.requests[0][1].startswith('/v1/coordination/')
    finally:
        backend.close()


@pytest.mark.parametrize('repository,method,args,kwargs,expected', CASES[4:], ids=[case[1] for case in CASES[4:]])
def test_legacy_adapter_mutations_remain_read_only(tmp_path, repository, method, args, kwargs, expected):
    transport = SessionTransport()
    backend = AuroraBackend(transport=transport, read_only=True)
    try:
        store = label_store(backend, ProfileScope(tmp_path, 'default'), read_only=backend._read_only)
        with pytest.raises(PermanentStoreError, match='read-only'):
            getattr(getattr(store, repository), method)(SessionId('missing'), *args, **kwargs)
        assert transport.requests == []
    finally:
        backend.close()


@pytest.mark.parametrize('field,method', [
    ('compression_fallback_streak', 'compression_fallback_streak'),
    ('compression_ineffective_count', 'compression_ineffective_count'),
    ('compression_overload_streak', 'compression_overload_streak'),
    ('compression_recovery_deadline', 'compression_recovery_deadline'),
])
def test_legacy_adapter_counter_reads_existing_session(tmp_path, field, method):
    transport = SessionTransport(session_wire('existing', metadata={field: 7}))
    backend = AuroraBackend(transport=transport)
    try:
        store = label_store(backend, ProfileScope(tmp_path, 'default'), read_only=backend._read_only)
        assert getattr(store.lineage, method)(SessionId('existing')) == 7
        assert len(transport.requests) == 1
        assert transport.requests[0][1] == '/v1/sessions/existing'
    finally:
        backend.close()


@pytest.mark.parametrize('method,args,key,value,result', [
    ('set_compression_fallback_streak', (-3,), 'compression_fallback_streak', 0, None),
    ('set_compression_ineffective_count', (4,), 'compression_ineffective_count', 4, None),
    ('set_compression_overload_streak', (5,), 'compression_overload_streak', 5, None),
    ('set_compression_recovery_deadline', (9.0,), 'compression_recovery_deadline', 9.0, None),
    ('increment_compression_overload_streak', (), 'compression_overload_streak', 8, 8),
])
def test_legacy_adapter_counter_writes_existing_session(tmp_path, method, args, key, value, result):
    transport = SessionTransport(session_wire('existing', metadata={'compression_overload_streak': 7}))
    backend = AuroraBackend(transport=transport)
    try:
        store = label_store(backend, ProfileScope(tmp_path, 'default'), read_only=backend._read_only)
        assert getattr(store.lineage, method)(SessionId('existing'), *args) == result
        assert transport.requests[-1] == (
            'PATCH', '/v1/sessions/existing/compression-state',
            {'body': {'values': {key: value}, 'merge_max': []}, 'entity': 'session', 'entity_id': 'existing'},
        )
    finally:
        backend.close()


def test_legacy_adapter_reopen_existing_session(tmp_path):
    transport = SessionTransport(session_wire('existing', ended_at='2026-12-01T00:00:00+00:00',
                                             metadata={'end_reason': 'user_closed'}))
    backend = AuroraBackend(transport=transport)
    try:
        store = label_store(backend, ProfileScope(tmp_path, 'default'), read_only=backend._read_only)
        assert store.sessions.reopen_if_explicitly_closed(SessionId('existing'), provenance='test') == 'user_closed'
        assert transport.requests[-1] == (
            'PUT', '/v1/sessions/existing',
            {'body': {'clear_ended_at': True, 'metadata': {'end_reason': None}}, 'entity_id': 'existing'},
        )
    finally:
        backend.close()
