"""Offline API identity cutover preserves replay without a runtime SQL reader."""
import hashlib
import json
import sqlite3

import pytest

from gateway.platforms.api_server_response_store import ResponseStore
from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore
from persistence.core.errors import PermanentStoreError, StoreUnavailable
from persistence.migrations import api_state
from tests.gateway import test_api_aurora_stores as _fixtures

documents = _fixtures.documents


def source_file(tmp_path, kind, populated):
    source = tmp_path / (kind + '.db')
    conn = sqlite3.connect(source)
    try:
        if kind == 'responses':
            conn.executescript('''
                CREATE TABLE responses(response_id TEXT PRIMARY KEY, data TEXT, accessed_at REAL);
                CREATE TABLE conversations(name TEXT PRIMARY KEY, response_id TEXT);
                CREATE TABLE response_keys(request_key TEXT PRIMARY KEY, fingerprint TEXT,
                    created_at INTEGER, model_json TEXT, settled_at REAL, response_id TEXT);
                CREATE TABLE response_admissions(request_key TEXT PRIMARY KEY, admission_id TEXT);
                CREATE TABLE response_output_order(request_key TEXT, item_id TEXT, output_index INTEGER);
            ''')
            if populated:
                conn.execute('INSERT INTO responses VALUES(?,?,?)', ('body', json.dumps({'response': {'id': 'body'}}), 12))
                conn.execute('INSERT INTO conversations VALUES(?,?)', ('thread', 'body'))
                conn.execute('INSERT INTO response_keys VALUES(?,?,?,?,?,?)', ('idem:live', 'digest', 10, '"accepted"', None, None))
                conn.execute('INSERT INTO response_admissions VALUES(?,?)', ('idem:live', 'admission'))
                conn.execute('INSERT INTO response_output_order VALUES(?,?,?)', ('idem:live', 'item', 4))
        else:
            conn.execute('''CREATE TABLE run_idempotency(scope TEXT, idempotency_key TEXT, fingerprint TEXT,
                run_id TEXT, status_json TEXT, owner_pid INTEGER, owner_started INTEGER,
                retention_until REAL, acknowledged_at REAL, created_at REAL, updated_at REAL)''')
            if populated:
                conn.execute('INSERT INTO run_idempotency VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    ('tenant', 'key', 'digest', 'unknown-run', '{"status":"running"}', 123, 456, 1000, None, 10, 12))
        conn.commit()
    finally:
        conn.close()
    return source, hashlib.sha256(source.read_bytes()).hexdigest()


@pytest.mark.parametrize('kind', ['responses', 'runs'])
@pytest.mark.parametrize('populated', [False, True])
def test_offline_cutover_is_insert_only_and_preserves_active_identities(documents, tmp_path, monkeypatch, kind, populated):
    wire, create = documents
    source, digest = source_file(tmp_path, kind, populated)
    before = source.read_bytes()
    wire.entries['unrelated'] = 'literal source bytes'
    monkeypatch.setattr(api_state, 'CPDocument', lambda home, key, initial: create(key, initial))
    result = api_state.import_source(tmp_path, source, digest, kind)
    assert result == {'key': api_state.READERS[kind][0], 'source_sha256': digest, 'imported': True}
    revision = wire.revision
    assert api_state.import_source(tmp_path, source, digest, kind) == result
    assert wire.revision == revision
    assert wire.entries['unrelated'] == 'literal source bytes'
    key = result['key']
    doc = create(key, {})
    doc.legacy_source = source
    assert doc.run(lambda state: state, write=False) == api_state.read_sealed_source(source, digest, kind)[1]
    if populated and kind == 'responses':
        store = ResponseStore(document=doc)
        assert store.request_admission('idem:live') == 'admission'
        assert not store.bind_request_key('idem:live', 'other')
        assert store.request_model('idem:live', 'new') == 'accepted'
        assert store.output_index('idem:live', 'item') == 4
        assert store.get_conversation('thread') == 'body'
        assert store.get('body') == {'response': {'id': 'body'}}
    elif populated:
        store = RunIdempotencyStore(document=doc)
        outcome, row = store.reserve('tenant', 'key', 'digest', 'must-not-run', {'status': 'running'})
        assert outcome == 'reused' and row['run_id'] == 'unknown-run'
        assert row['owner_pid'] == 123 and row['owner_started'] == 456
        store.update_status('unknown-run', {'status': 'completed'})
    else:
        doc.run(lambda state: state.update(changed=True))
    current = wire.entries.copy()
    with pytest.raises(PermanentStoreError, match='refusing overwrite'):
        api_state.import_source(tmp_path, source, digest, kind)
    assert wire.entries == current
    assert source.read_bytes() == before


def test_source_refusal_precedes_remote_access(tmp_path, monkeypatch):
    source, digest = source_file(tmp_path, 'runs', False)
    def forbidden(*args, **kwargs):
        pytest.fail('invalid source reached remote construction')
    monkeypatch.setattr(api_state, 'CPDocument', forbidden)
    with pytest.raises(PermanentStoreError, match='digest mismatch'):
        api_state.import_source(tmp_path, source, '0' * 64, 'runs')
    sidecar = source.with_name(source.name + '-wal')
    sidecar.write_bytes(b'retained WAL')
    with pytest.raises(PermanentStoreError, match='standalone snapshot'):
        api_state.import_source(tmp_path, source, digest, 'runs')
    sidecar.unlink()
    linked = tmp_path / 'link.db'
    linked.symlink_to(source)
    with pytest.raises(PermanentStoreError, match='regular sealed source'):
        api_state.import_source(tmp_path, linked, digest, 'runs')


def test_unknown_import_ack_is_not_replayed(documents, tmp_path, monkeypatch):
    wire, create = documents
    source, digest = source_file(tmp_path, 'runs', True)
    monkeypatch.setattr(api_state, 'CPDocument', lambda home, key, initial: create(key, initial))
    original = wire.request
    attempts = []
    def request(method, path, **kwargs):
        reply = original(method, path, **kwargs)
        if path.endswith('/snapshot/replace'):
            attempts.append(path)
            raise StoreUnavailable('committed reply lost')
        return reply
    monkeypatch.setattr(wire, 'request', request)
    with pytest.raises(StoreUnavailable, match='reply lost'):
        api_state.import_source(tmp_path, source, digest, 'runs')
    assert len(attempts) == 1
    assert json.loads(wire.entries['api.runs.v1'])['data']['rows'][0]['run_id'] == 'unknown-run'
