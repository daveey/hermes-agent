"""Behavioral qualification of the API stores through CP metadata CAS."""
from __future__ import annotations

import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway.platforms.api_server_response_store import ResponseStore
from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore
from persistence.aurora.coordination_cp.document import CPDocument
from persistence.core.errors import StoreUnavailable


class MetadataWire:
    """Linearizable metadata protocol fixture; no SQLite engine is used."""
    def __init__(self):
        self.entries = {}
        self.revision = 0
        self.lock = threading.Lock()
        self.writes = 0
        self.lose_ack = False
        self.conflict = False

    def request(self, method, path, *, body=None, query=None, **kwargs):
        with self.lock:
            args = body if body is not None else query
            assert args['install_id'] == 'a' * 32
            assert args['profile_home'].startswith('/')
            if path.endswith('/snapshot/read'):
                return {'revision': self.revision, 'entries': [dict(key=k, value=v) for k, v in self.entries.items()]}
            if path.endswith('/snapshot/replace'):
                assert args['expected_revision'] == self.revision
                self.entries = {r['key']: r['value'] for r in args['entries']}
                self.revision += 1
                return {'revision': self.revision}
            if path.endswith('/replace'):
                key = args['key']
                if self.conflict:
                    # A competing winner changes only the document generation.
                    current = json.loads(self.entries[key])
                    current['revision'] += 1
                    self.entries[key] = json.dumps(current)
                    self.conflict = False
                if self.entries.get(key) != args['expected']:
                    return {'replaced': False}
                self.entries[key] = args['value']
                self.writes += 1
                if self.lose_ack:
                    raise StoreUnavailable('committed reply lost')
                return {'replaced': True}
            assert method == 'GET'
            return {'value': self.entries.get(args['key'])}

    def close(self):
        pass


@pytest.fixture
def documents(tmp_path, monkeypatch):
    from persistence.aurora.coordination_cp import document
    wire = MetadataWire()
    (tmp_path / 'install_id').write_text('a' * 32)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(document, 'AuroraTransport', lambda: wire)
    def create(key, initial):
        return CPDocument(tmp_path, key, initial)
    return wire, create


def test_two_handles_reserve_once_and_keep_unknown_outcome(documents):
    wire, create = documents
    stores = [RunIdempotencyStore(document=create('runs', {'rows': []})) for _ in range(2)]
    barrier = threading.Barrier(2)
    def reserve(index):
        barrier.wait()
        return stores[index].reserve('tenant', 'key', 'digest', f'run-{index}', {'status': 'running'})
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(reserve, range(2)))
    assert sorted(r[0] for r in results) == ['created', 'reused']
    assert results[0][1]['run_id'] == results[1][1]['run_id']
    assert stores[0].lookup('other', 'key', 'digest') == ('missing', None)
    assert stores[1].lookup('tenant', 'key', 'different')[0] == 'conflict'
    wire.lose_ack = True
    writes = wire.writes
    with pytest.raises(StoreUnavailable, match='reply lost'):
        stores[0].reserve('tenant', 'lost', 'digest', 'lost-run', {'status': 'running'})
    assert wire.writes == writes + 1
    wire.lose_ack = False
    assert stores[1].lookup('tenant', 'lost', 'digest')[1]['run_id'] == 'lost-run'


def test_document_cas_preserves_unrelated_metadata_and_retries_only_conflict(documents):
    wire, create = documents
    wire.entries['foreign'] = 'literal unrelated bytes'
    doc = create('doc', {'count': 0})
    doc.run(lambda state: state.update(count=1))
    wire.conflict = True
    calls = []
    def increment(state):
        calls.append(1)
        state['count'] += 1
        return state['count']
    assert doc.run(increment) == 2
    assert len(calls) == 2
    assert wire.entries['foreign'] == 'literal unrelated bytes'
    doc.close()
    with pytest.raises(StoreUnavailable, match='closed'):
        doc.run(increment)


def test_responses_identity_survives_body_eviction_and_reopen(documents):
    _, create = documents
    initial = {'responses': {}, 'conversations': {}, 'keys': {}}
    store = ResponseStore(max_size=1, max_identities=2, document=create('responses', initial))
    assert store.bind_request_key('idem:k', 'fingerprint', model='accepted-model')
    assert not store.bind_request_key('idem:k', 'other')
    assert store.output_index('idem:k', 'b') == 0
    assert store.output_index('idem:k', 'a') == 1
    store.put('idem:k', {'response': {'id': 'response-k'}})
    store.put('ordinary', {'value': 1})
    assert store.get('idem:k') is None
    store.close()
    reopened = ResponseStore(max_size=1, document=create('responses', initial))
    assert reopened.request_model('idem:k', 'new-model') == 'accepted-model'
    assert reopened.output_index('idem:k', 'b') == 0
    assert reopened.delete('response-k')
    assert reopened.request_created_at('idem:k') is None


def test_run_close_is_tenant_scoped_and_nonterminal_never_ages_out(documents, monkeypatch):
    _, create = documents
    store = RunIdempotencyStore(document=create('runs', {'rows': []}))
    store.reserve('tenant', 'running', 'fp', 'run', {'status': 'running'})
    monkeypatch.setattr('gateway.platforms.api_server_run_idempotency.time.time', lambda: 10**12)
    assert store.lookup('tenant', 'running', 'fp')[0] == 'reused'
    assert store.find_or_close('tenant', 'closed') == ('closed', None)
    assert store.reserve('tenant', 'closed', 'fp', 'no-run', {'status': 'running'})[0] == 'conflict'
    assert store.reserve('other', 'closed', 'fp', 'other-run', {'status': 'running'})[0] == 'created'


def test_no_memory_fallback():
    with pytest.raises(ValueError, match='durable Aurora'):
        ResponseStore(db_path=':memory:')
    with pytest.raises(ValueError, match='durable Aurora'):
        RunIdempotencyStore(':memory:')

def test_unavailable_aurora_never_downgrades_idempotency(documents, monkeypatch):
    _, create = documents
    store = RunIdempotencyStore(document=create('runs', {'rows': []}))
    def unavailable(*args, **kwargs):
        raise StoreUnavailable('offline')
    monkeypatch.setattr(store._document, 'run', unavailable)
    with pytest.raises(StoreUnavailable, match='offline'):
        store.reserve('scope', 'key', 'digest', 'run', {'status': 'queued'})
    assert store.durable


def test_existing_source_cannot_be_silently_abandoned(documents, tmp_path):
    _, create = documents
    legacy = tmp_path / 'runs_idempotency.db'
    legacy.write_bytes(b'retained source sentinel')
    doc = create('runs', {'rows': []})
    doc.legacy_source = legacy
    for write in (False, True):
        with pytest.raises(StoreUnavailable, match='explicit migration'):
            doc.run(lambda state: state['rows'], write=write)
    assert legacy.read_bytes() == b'retained source sentinel'


@pytest.mark.parametrize('name', ['response_store.db', 'runs_idempotency.db'])
@pytest.mark.parametrize('suffix', ['-wal', '-shm', '-journal'])
def test_sidecar_only_generation_refuses_empty_state_admission(documents, tmp_path, name, suffix):
    wire, create = documents
    legacy = tmp_path / name
    sidecar = legacy.with_name(legacy.name + suffix)
    sidecar.write_bytes(b'unresolved legacy generation')
    doc = create('unmigrated', {'rows': []})
    doc.legacy_source = legacy
    assert not legacy.exists()
    for write in (False, True):
        with pytest.raises(StoreUnavailable, match='explicit migration'):
            doc.run(lambda state: state.update(rows=['must not publish']), write=write)
    assert wire.entries == {} and wire.revision == 0 and wire.writes == 0
    assert sidecar.read_bytes() == b'unresolved legacy generation'


def test_uninspectable_generation_refuses_before_publication(documents, tmp_path, monkeypatch):
    from pathlib import Path
    wire, create = documents
    legacy = tmp_path / 'runs_idempotency.db'
    doc = create('unmigrated', {'rows': []})
    doc.legacy_source = legacy
    original = Path.lstat
    def uninspectable(path, *args, **kwargs):
        if path == legacy.with_name(legacy.name + '-wal'):
            raise PermissionError('uninspectable legacy sidecar')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'lstat', uninspectable)
    with pytest.raises(StoreUnavailable, match='custody is unavailable'):
        doc.run(lambda state: state.update(rows=['must not publish']))
    assert wire.entries == {} and wire.revision == 0 and wire.writes == 0
