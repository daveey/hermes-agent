"""Lossless core receipt switch against a loopback CP protocol fixture.

The fixture is not PostgreSQL qualification: it exercises actual core HTTP,
owner routing, pure-reducer CAS, raw stored bytes and public binding reads.
"""
import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest

from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.receipt_storage import ReceiptStorage, ResultStorage, RESULT_TAG
from persistence.aurora.coordination_cp.snapshots import Snapshots, canonical, digest
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.aurora.coordination_cp.transport import PhysicalTransport
from persistence.core.context import ProfileScope
from persistence.core.errors import CapabilityUnsupported, PersistenceError, StoreUnavailable
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.terminal import RESULT_PREFIX
from tests.persistence.aurora import test_cp_bindings as contracts
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


def client(state):
    owner = Owner('a' * 32, '/fixture')
    transport = PhysicalTransport(state.remote.transport, owner)
    return CoordinationClient(transport, owner, receipts=ReceiptStorage(Snapshots(transport)))


@pytest.fixture
def cp(owned_graph):
    state = owned_graph
    state.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='current')]
    state.client = client(state)
    state.transaction = GraphTransaction(state.client, read_only=False, preserve_epoch=True, paginated=True)
    state.bindings = CPBindings(state.transaction)
    return state


def binding(config=None):
    spec = contracts.spec()
    config = '{ "unicode": "🌊", "float": -0.0, "huge": "' + 'x' * 200000 + '" }' if config is None else config
    return replace(spec, policy=dict(spec.policy, config_json=config))


def raw_policy(cp):
    return next(row['value'] for row in cp.snapshot['authority']['receipts'] if row['key'].startswith(POLICY_PREFIX))


def test_public_reserve_retry_reset_and_cold_direct_read(cp):
    spec = binding()
    first = cp.bindings.reserve(epoch=1, binding=spec, owner=None)
    assert first.created and first.binding.policy == spec.policy
    stored = json.loads(raw_policy(cp))
    assert stored['policy']['config_json'] == {'v': 1, 'config_hash': digest(spec.policy['config_json'])}
    assert len(raw_policy(cp).encode()) < 2048
    assert cp.snapshot_calls == [('PUT', digest(spec.policy['config_json']))]
    assert not cp.bindings.reserve(epoch=1, binding=spec, owner=None).created
    assert cp.bindings.receipt(spec.session_id).policy == spec.policy
    cp.bindings.reset_target(epoch=1, parent_session_id=spec.session_id, entry=dict(spec.entry, session_id='child'))
    assert json.loads(raw_policy(cp))['policy'] == stored['policy']
    cold = client(cp)
    ctx = Context(cold.transport, ProfileScope(profile_dir=Path('/fixture'), name='p'), False, coordination_owner=cold.owner)
    repo = CPBindings(GraphTransaction(cold, read_only=False), ctx)
    restored = repo.receipt(spec.session_id)
    assert restored.policy == spec.policy and restored.current_target == 'child'
    assert cp.snapshot_calls[-1] == ('GET', digest(spec.policy['config_json']))
    calls = len(cp.snapshot_calls)
    assert repo.receipt(spec.session_id) == restored
    assert len(cp.snapshot_calls) == calls


def test_legacy_inline_and_unversioned_pointer_stay_literal(cp):
    spec = binding('{ "before": 1e+20 }')
    value = dict(profile_id='p', principal_id='u', request_id='r', session_id=spec.session_id,
                 route=spec.route, entry=dict(spec.entry), policy=dict(spec.policy))
    text = json.dumps(value, indent=2)
    cp.snapshot['authority']['receipts'] = [dict(key=POLICY_PREFIX + spec.session_id, value=text)]
    assert cp.bindings.receipt(spec.session_id).policy == spec.policy
    assert raw_policy(cp) == text and not cp.snapshot_calls
    value['policy']['config_json'] = {'config_hash': 'a' * 64}
    raw = json.dumps(value)
    assert cp.client.receipts.policy(raw, write=False) == raw
    assert not cp.snapshot_calls


def test_snapshot_missing_corrupt_and_failed_upload_never_publish(cp, monkeypatch):
    snapshots = cp.client.receipts.snapshots
    transport = snapshots.transport
    original = transport.request
    def fail(method, path, **kwargs):
        if method == 'PUT':
            return {'config_hash': path.rsplit('/', 1)[1], 'payload': 'wrong', 'byte_size': 7}
        return original(method, path, **kwargs)
    monkeypatch.setattr(transport, 'request', fail)
    with pytest.raises(StoreUnavailable):
        cp.bindings.reserve(epoch=1, binding=binding(), owner=None)
    assert cp.replaces == 0 and cp.snapshot['authority']['receipts'] == []
    monkeypatch.setattr(transport, 'request', original)
    with pytest.raises(PersistenceError):
        snapshots.get('f' * 64)
    assert snapshots._cache == {}


def test_real_transport_closed_and_foreign_route_fences(cp):
    transport = cp.client.transport
    with pytest.raises(CapabilityUnsupported):
        transport.request('DELETE', '/v1/coordination/config-snapshots/' + 'a' * 64)
    with pytest.raises(CapabilityUnsupported):
        transport.request('GET', '/v1/coordination/config-snapshots/not-a-hash')
    transport.close()
    with pytest.raises(StoreUnavailable):
        cp.client.receipts.snapshots.put('new')


def test_result_chunks_round_trip_and_raw_receipt_boundary(cp):
    text = json.dumps({'result': {'messages': [{'role': 'tool', 'content': '🌊' * 700000}],
                                'final_response': 'exact reply'}, 'admission_id': 'a'}, ensure_ascii=False)
    results = cp.client.receipts.results
    stored = results.store(text)
    assert len(stored.encode()) < 2048 and stored.startswith(RESULT_TAG)
    cold = ResultStorage(Snapshots(cp.client.transport))
    assert cold.load(stored) == text
    row = {'key': RESULT_PREFIX + 'a', 'value': text}
    assert cp.client.receipts.rows(cp.client.receipts.rows(row, write=True), write=False) == row
    assert results.store('{"legacy": true}') == '{"legacy": true}'
    collision = json.dumps({RESULT_TAG: {'caller': 'literal'}})
    assert results.load(collision) == collision
    assert results.load(results.store(collision)) == collision
    historical = '{"_aurora_result_snapshot_v1":{"caller":"literal"}}'
    assert results.load(historical) == historical
    manifest_literal = json.dumps({'_aurora_result_snapshot_v1': {
        'chunks': ['f' * 64], 'byte_size': 200000, 'sha256': '0' * 64}})
    assert results.load(manifest_literal) == manifest_literal


@pytest.mark.parametrize('mutation', ['hash', 'size', 'chunk_type', 'count', 'missing'])
def test_result_corruption_fails_closed(cp, mutation):
    results = cp.client.receipts.results
    saved = results.store(json.dumps({'reply': 'x' * 200000}))
    ref = json.loads(saved[len(RESULT_TAG):])
    if mutation == 'hash': ref['sha256'] = '0' * 64
    if mutation == 'size': ref['byte_size'] -= 1
    if mutation == 'chunk_type': ref['chunks'] = [42]
    if mutation == 'count': ref['chunks'] *= 300
    if mutation == 'missing': ref['chunks'] = ['f' * 64]
    with pytest.raises(PersistenceError):
        ResultStorage(Snapshots(cp.client.transport)).load(RESULT_TAG + json.dumps(ref))


def test_snapshot_cache_is_detached_and_bounded(cp, monkeypatch):
    import persistence.aurora.coordination_cp.snapshots as module

    monkeypatch.setattr(module, 'CACHE_BYTES', 40)
    cache = Snapshots(cp.client.transport)
    key = cache.put({'a': [1]})
    first = cache.get(key)
    first['a'].append(2)
    assert cache.get(key) == {'a': [1]}
    cache.put('x' * 35)
    assert key not in cache._cache and cache._bytes <= 40
    assert cache.get(key) == {'a': [1]}


def test_original_cut_tokens_and_metadata_are_not_rewritten(cp):
    raw = canonical({'policy': {'config_json': '{"frozen":true}'}}).decode()
    body = {'original': {'receipts': [{'key': POLICY_PREFIX + 's', 'value': raw}]},
            'cut': 'opaque-cut', 'metadata': {'entries': [{'key': POLICY_PREFIX + 's', 'value': raw}]}}
    stored = cp.client.receipts.request('worker-graph/replace', copy.deepcopy(body))
    assert stored['cut'] == body['cut'] and stored['metadata'] == body['metadata']
    assert stored['original'] == body['original']
    assert cp.client.receipts.response('original/read', stored) == body


def test_opaque_inline_spelling_and_duplicate_labels_survive_full_graph_round_trip(cp):
    text = '{ "policy": {"config_json":"first", "config_json":"last"}, "session_id":"s" }'
    row = {'key': POLICY_PREFIX + 's', 'value': text}
    graph = {'authority': {'receipts': [row]}}
    assert cp.client.receipts.response('worker-graph/read', copy.deepcopy(graph)) == graph
    assert cp.client.receipts.request('worker-graph/replace', copy.deepcopy(graph)) == graph
    assert cp.snapshot_calls == []


@pytest.mark.parametrize('text', [
    '{"policy":{"config_json":"frozen"},"unknown":NaN}',
    '{"policy":{"config_json":"frozen"},"unknown":Infinity}',
])
def test_opaque_malformed_cells_never_block_unrelated_writes(cp, text):
    row = {'key': POLICY_PREFIX + 's', 'value': text}
    assert cp.client.receipts.rows(row, write=False) == row
    assert cp.client.receipts.rows(row, write=True) == row
    assert cp.snapshot_calls == []


def test_opaque_recursion_failures_never_block_unrelated_writes(cp, monkeypatch):
    import persistence.aurora.coordination_cp.receipt_storage as storage

    row = {'key': POLICY_PREFIX + 's', 'value': 'opaque legacy cell'}
    def exhausted(*args, **kwargs):
        raise RecursionError('decoder depth exhausted')
    monkeypatch.setattr(storage.json, 'loads', exhausted)
    assert cp.client.receipts.rows(row, write=False) == row
    assert cp.client.receipts.rows(row, write=True) == row
    assert cp.snapshot_calls == []


def test_pruned_v1_policy_snapshot_404_stays_opaque_without_bricking_unrelated_bindings(cp, monkeypatch):
    # Seed 5 distinct 404 hashes (plus a duplicate reference) to prove >=3 HTTP 404s
    # neither trip AuroraTransport._circuit (threshold=3) nor re-fetch duplicate absent hashes.
    orphans = {}
    for idx, ch in enumerate(('a', 'b', 'c', 'd', 'e', 'e')):
        sid = f'orphan-dec7-{idx}'
        raw = canonical({
            'session_id': sid,
            'policy': {'config_json': {'v': 1, 'config_hash': ch * 64}},
        }).decode()
        orphans[sid] = raw
        cp.snapshot['authority']['receipts'].append({'key': POLICY_PREFIX + sid, 'value': raw})

    # Unrelated session reserve + cold read succeed without crashing or opening _circuit,
    # and all orphaned raw wire references are preserved byte-for-byte across CAS replace.
    spec = binding()
    reserved = cp.bindings.reserve(epoch=1, binding=spec, owner=None)
    assert reserved.created and reserved.binding.policy == spec.policy
    cold = client(cp)
    ctx = Context(cold.transport, ProfileScope(profile_dir=Path('/fixture'), name='p'), False, coordination_owner=cold.owner)
    repo = CPBindings(GraphTransaction(cold, read_only=False), ctx)
    before_calls = len(cp.snapshot_calls)
    # Full graph decode exercises all 5 distinct 404 hashes + duplicate 'e'*64 + valid spec hash in one pass
    cold.call('worker-graph/read')
    assert cold.transport._transport._circuit.failures == 0
    assert len(cp.snapshot_calls) - before_calls == 6
    assert repo.receipt(spec.session_id).policy == spec.policy

    by_key = {r['key']: r['value'] for r in cp.snapshot['authority']['receipts']}
    for sid, raw in orphans.items():
        assert by_key[POLICY_PREFIX + sid] == raw

    # Transport outages (503 / StoreUnavailable) must STILL raise StoreUnavailable, never masquerade as 404.
    def outage(method, path, **kwargs):
        raise StoreUnavailable('CP 503')
    monkeypatch.setattr(cold.receipts.snapshots.transport, 'request', outage)
    with pytest.raises(StoreUnavailable, match='CP 503'):
        cold.receipts.policy(orphans['orphan-dec7-0'], write=False)
