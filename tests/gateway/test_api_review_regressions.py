"""Cross-process publication predicates and typed outage/retirement boundaries."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway.platforms import api_server_openai_routes as routes
from gateway.platforms.api_server_response_store import ResponseStore
from gateway.platforms.api_run_state.publication import StatusPublication
from persistence.core.errors import StoreUnavailable
import tests.gateway.test_api_aurora_stores as _fixtures

documents = _fixtures.documents


def test_response_store_defers_acquisition_to_off_loop_operation(monkeypatch, tmp_path):
    from gateway.platforms import api_server_response_store as stores
    from tests.gateway.aurora_api_fixture import MemoryDocument
    import threading

    loop_thread = threading.get_ident()
    acquisitions = []
    backing = {'lock': threading.RLock(), 'state': {'responses': {}, 'conversations': {}, 'keys': {}}}
    def factory(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        acquisitions.append(args)
        return MemoryDocument(backing)
    monkeypatch.setattr(stores, 'open_coordination_document', factory)
    async def exercise():
        store = ResponseStore(db_path=str(tmp_path / 'response_store.db'))
        assert not acquisitions
        try:
            assert await store.off_loop(store.get, 'missing') is None
            assert await store.off_loop(store.get, 'missing-again') is None
            assert len(acquisitions) == 1
        finally:
            store.close()
        never_opened = ResponseStore(db_path=str(tmp_path / 'response_store.db'))
        never_opened.close()
        assert len(acquisitions) == 1
        with pytest.raises(StoreUnavailable, match='closed'):
            await never_opened.off_loop(never_opened.get, 'missing')
        assert len(acquisitions) == 1
    asyncio.run(exercise())


def test_missing_migrated_model_is_filled_once_under_document_cas(documents):
    wire, create = documents
    initial = {'responses': {}, 'conversations': {}, 'keys': {}}
    first = ResponseStore(document=create('model-fallback', initial))
    other = ResponseStore(document=create('model-fallback', initial))
    try:
        assert first.bind_request_key('idem:legacy', 'digest')
        assert first.request_model('idem:legacy', 'accepted-fallback') == 'accepted-fallback'
        assert other.request_model('idem:legacy', 'new-routing-model') == 'accepted-fallback'
        assert first.bind_request_key('idem:unknown', 'digest')
        wire.lose_ack = True
        before = wire.writes
        with pytest.raises(StoreUnavailable, match='reply lost'):
            first.request_model('idem:unknown', 'committed-fallback')
        assert wire.writes == before + 1
        wire.lose_ack = False
        assert other.request_model('idem:unknown', 'must-not-replace') == 'committed-fallback'
        assert other.request_model('absent', 'unchanged-fallback') == 'unchanged-fallback'
    finally:
        first.close()
        other.close()


@pytest.mark.parametrize('streaming', [False, True])
def test_terminal_replay_rechecks_pointer_after_competing_cas(documents, monkeypatch, streaming):
    wire, create = documents
    first = ResponseStore(document=create('responses', {'responses': {}, 'conversations': {}, 'keys': {}}))
    other = ResponseStore(document=create('responses', {'responses': {}, 'conversations': {}, 'keys': {}}))
    try:
        first.set_conversation('thread', 'old')
        original = wire.request
        injected = []
        def request(method, path, **kwargs):
            if path.endswith('/replace') and not path.endswith('/snapshot/replace') and not injected:
                injected.append(True)
                other.set_conversation('thread', 'newer')
            return original(method, path, **kwargs)
        monkeypatch.setattr(wire, 'request', request)
        response = {'id': 'old', 'status': 'completed'}
        if streaming:
            stream = object.__new__(routes._ResponsesStream)
            stream.response_store, stream.response_id = first, 'old'
            stream.durable_key = ('idem:key', 'fingerprint')
            stream.terminal_snapshot_persisted = False
            stream.conversation, stream.terminal_replay = 'thread', True
            stream.instructions, stream.session_id = None, 'session'
            stream._persist_snapshot(response, [], 'session')
            assert stream.terminal_snapshot_persisted
        else:
            routes._store_nonstream_response(first, ('old', {'response': response}),
                ('idem:key', {'response': response}), 'thread', True)
            assert first.get('idem:key')['response'] == response
        assert injected == [True]
        assert other.get_conversation('thread') == 'newer'
        assert first.get('old')['response'] == response
    finally:
        first.close()
        other.close()


@pytest.mark.parametrize('operation', ['get', 'delete', 'replay'])
def test_responses_outage_returns_typed_503_before_headers(operation):
    class Adapter(routes.OpenAICompatRoutesMixin):
        gateway_runner = SimpleNamespace(session_authority=object())
        def _check_auth(self, request):
            return None
        def _run_idempotency_scope(self, request):
            return 'tenant'
        def _current_response_store(self):
            raise StoreUnavailable('unavailable fixture')
    request = SimpleNamespace(match_info={'response_id': 'old'}, headers={'Idempotency-Key': 'key'})
    adapter = Adapter()
    if operation == 'replay':
        result = asyncio.run(adapter._responses_durable_replay(request, {'input': 'hello'}, False))[-1]
    else:
        result = asyncio.run(getattr(adapter, '_handle_' + operation + '_response')(request))
    assert result.status == 503
    assert json.loads(result.body)['error']['code'] == 'storage_unavailable'
    assert result.headers['Retry-After'] == '1'


def test_ttl_cleanup_reclaims_acknowledged_future_but_keeps_unknown():
    from gateway.platforms.api_server_runs import _sweep_orphaned_runs_once
    publication = StatusPublication()
    class Store:
        def update_status(self, run_id, status):
            if run_id == 'unknown':
                raise StoreUnavailable('committed reply lost')
    owner = SimpleNamespace(_run_status_publication=publication, _run_streams_created={},
        _run_statuses={key: {'status': 'completed', 'updated_at': 0} for key in ('done', 'unknown')},
        _run_idempotency_ids={'done', 'unknown'}, _RUN_STATUS_TTL=1,
        _release_run_owner_if_forgotten=lambda run_id: None)
    try:
        publication.submit(Store(), 'done', {})
        publication.barrier('done').result(timeout=5)
        publication.submit(Store(), 'unknown', {})
        with pytest.raises(StoreUnavailable):
            publication.barrier('unknown').result(timeout=5)
        _sweep_orphaned_runs_once(owner, now=10)
        assert publication.barrier('done') is None
        assert 'done' not in owner._run_statuses
        assert publication.barrier('unknown') is not None
        assert 'unknown' in owner._run_statuses
    finally:
        publication.close()
