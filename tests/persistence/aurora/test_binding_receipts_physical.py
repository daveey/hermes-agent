"""Original state_meta receipt reads: exact namespace, SQL predicates and index order."""
import copy
import json
import sqlite3
from pathlib import Path

import pytest
from persistence.authority.receipt_codec import binding_record

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests._fixtures.persistence_sqlite.authority import _local
from persistence.authority.metadata_keys import POLICY_PREFIX
from tests.persistence.aurora import test_cp_bindings as bindings
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


def receipt(sid='logical', **changes):
    spec = bindings.spec(sid)
    return dict(profile_id=spec.profile_id, principal_id=spec.principal_id,
        request_id=spec.request_id, session_id=sid, route=spec.route,
        entry=dict(spec.entry), policy=dict(spec.policy), lineage=[sid, 'segment'], **changes)


@pytest.fixture
def cp(owned_graph):
    client = CoordinationClient(owned_graph.remote.transport, Owner('a'*32, '/fixture'))
    owned_graph.transaction = GraphTransaction(client, read_only=False)
    ctx = Context(owned_graph.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='not-owner'),
                  False, coordination_owner=client.owner)
    owned_graph.bindings = CPBindings(owned_graph.transaction, ctx)
    return owned_graph


def raw(cp, key, value):
    cp.snapshot['authority']['receipts'].append(dict(key=key, value=value))


def metadata(cp, key, value):
    cp.snapshot['metadata']['entries'].append(dict(key=key, value=value))


def outcome(call):
    try:
        return ('ok', call())
    except AuthorityRefusal as exc:
        return ('refused', exc.reason)


def oracle(cp, operation, sid='logical'):
    with _SQLITE(':memory:') as conn:
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        conn.executemany('INSERT INTO state_meta VALUES(?,?)',
            [(r['key'], r['value']) for r in cp.snapshot['authority']['receipts']])
        if operation == 'receipt':
            row = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX+sid,)).fetchone()
            if row is None:
                return ('refused', 'storage_unavailable')
            try:
                value = json.loads(row[0])
                if not isinstance(value, dict):
                    raise ValueError('not a receipt')
                return outcome(lambda: binding_record(value))
            except (TypeError, ValueError):
                return ('refused', 'storage_unavailable')
        if operation == 'local_session_ids':
            return ('ok', [r[0][len(POLICY_PREFIX):] for r in conn.execute(
                'SELECT key FROM state_meta WHERE key LIKE ?', (POLICY_PREFIX+'%',))])
        found = []
        for (value,) in conn.execute('SELECT value FROM state_meta WHERE key GLOB ?', (POLICY_PREFIX+'*',)):
            try:
                saved = json.loads(value)
            except (TypeError, ValueError):
                continue
            owner = saved.get('session_id') if isinstance(saved, dict) else None
            lineage = saved.get('lineage') if isinstance(owner, str) else None
            if isinstance(lineage, list):
                found.append((owner, tuple(s for s in lineage if isinstance(s, str))))
        return ('ok', found)


def actual(cp, operation, sid='logical'):
    result = outcome(lambda: getattr(cp.bindings, operation)(sid) if operation == 'receipt'
                     else getattr(cp.bindings, operation)())
    if operation == 'list_lineages' and result[0] == 'ok':
        return ('ok', [(r.owner, r.lineage) for r in result[1]])
    return result


@pytest.mark.parametrize('operation', ['receipt', 'local_session_ids', 'list_lineages'])
@pytest.mark.parametrize('saved', [None, '{bad', 'null', '[]', '{}',
    '{"session_id":"first","session_id":"logical","lineage":["logical",2,null,"logical"]}',
    '{"session_id":"logical","lineage":["a"],"lineage":["z"]}'])
def test_raw_receipt_catalog_and_exact_read_match_original_sql(cp, operation, saved):
    raw(cp, POLICY_PREFIX+'logical', saved)
    metadata(cp, POLICY_PREFIX+'logical', json.dumps(receipt('shadow')))
    before = copy.deepcopy(cp.snapshot)
    assert actual(cp, operation) == oracle(cp, operation)
    assert cp.reads == 1 and cp.replaces == 0 and cp.snapshot == before


@pytest.mark.parametrize('operation', ['receipt', 'local_session_ids', 'list_lineages'])
def test_encoded_coordination_namespace_is_not_a_raw_receipt_fallback(cp, operation):
    metadata(cp, POLICY_PREFIX+'logical', json.dumps(receipt()))
    before = copy.deepcopy(cp.snapshot)
    assert actual(cp, operation) == oracle(cp, operation)
    assert cp.reads == 1 and cp.replaces == 0 and cp.snapshot == before


@pytest.mark.parametrize('operation', ['local_session_ids', 'list_lineages'])
def test_catalog_uses_original_key_index_order_not_import_row_order(cp, operation):
    for sid in ['z', 'é', 'a', '', '\x00suffix', 'A', '🌊']:
        raw(cp, POLICY_PREFIX+sid, json.dumps(receipt(sid)))
    assert actual(cp, operation) == oracle(cp, operation)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('key', [POLICY_PREFIX+'literal', POLICY_PREFIX.upper()+'ASCII',
    POLICY_PREFIX.replace('_', 'X')+'wildcard', POLICY_PREFIX.replace('_', '🌊')+'wide',
    POLICY_PREFIX.replace('_', '')+'missing', POLICY_PREFIX.replace('_', '\x00')+'truncated',
    POLICY_PREFIX+'nul\x00suffix', POLICY_PREFIX+'\x00suffix',
    'gateway.local_polİcy.v1.unicode', 'gateway.local_polıcy.v1.unicode',
    'unrelated', POLICY_PREFIX[:-1]])
@pytest.mark.parametrize('operation', ['local_session_ids', 'list_lineages'])
def test_like_ascii_underscore_and_glob_binary_predicates_are_distinct(cp, key, operation):
    raw(cp, key, json.dumps(receipt()))
    assert actual(cp, operation) == oracle(cp, operation)


def test_exact_lookup_retains_raw_duplicate_policy_and_literal_nul(cp):
    saved = receipt()
    saved['policy'] = {'raw': 'literal\x00🌊'}
    text = json.dumps(saved).replace('"profile_id": "p"', '"profile_id": "first", "profile_id": "p"')
    raw(cp, POLICY_PREFIX+'logical', text)
    metadata(cp, POLICY_PREFIX+'logical', json.dumps(receipt('wrong')))
    assert actual(cp, 'receipt') == oracle(cp, 'receipt')
    assert cp.bindings.receipt('logical').policy['raw'] == 'literal\x00🌊'
    assert cp.replaces == 0


@pytest.mark.parametrize('operation', ['receipt', 'local_session_ids', 'list_lineages'])
@pytest.mark.parametrize('status,reason', [(409, 'owner_mismatch'), (409, 'storage_unavailable'),
    (503, 'unavailable'), (0, '')])
def test_cp_refusal_or_unknown_read_never_selects_encoded_fallback_or_retries(cp, operation, status, reason):
    metadata(cp, POLICY_PREFIX+'logical', json.dumps(receipt()))
    cp.read_reply = status, {'detail': {'reason': reason}}
    with pytest.raises(PersistenceError):
        getattr(cp.bindings, operation)('logical') if operation == 'receipt' else getattr(cp.bindings, operation)()
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('operation', ['receipt', 'local_session_ids', 'list_lineages'])
def test_readonly_handle_support_and_closed_handle_before_http(cp, operation):
    raw(cp, POLICY_PREFIX+'logical', json.dumps(receipt()))
    cp.transaction.read_only = True
    assert actual(cp, operation) == oracle(cp, operation)
    cp.transaction.close()
    with pytest.raises(PersistenceError):
        actual(cp, operation)
    assert cp.reads == 1 and cp.replaces == 0


def test_focused_receipt_reads_are_fresh_and_do_not_materialize_graph(cp):
    raw(cp, POLICY_PREFIX+'logical', json.dumps(receipt()))
    before = copy.deepcopy(cp.snapshot)
    assert cp.bindings.receipt('logical').policy == receipt()['policy']
    updated = receipt()
    updated['policy'] = {'changed': True}
    cp.snapshot['authority']['receipts'][0]['value'] = json.dumps(updated)
    assert cp.bindings.receipt('logical').policy == {'changed': True}
    assert cp.requests == [('/v1/coordination/runtime/bindings/receipt/read', {'session_id': 'logical'})]*2
    assert cp.snapshot['revisions'] == before['revisions'] and cp.replaces == 0


@pytest.mark.parametrize('reply', [{}, {'value': 1}, {'value': {}}, {'value': 'null', 'extra': True}])
def test_focused_receipt_response_is_exact_and_never_falls_back(cp, reply):
    raw(cp, POLICY_PREFIX+'logical', json.dumps(receipt()))
    cp.read_reply = 200, reply
    with pytest.raises(PersistenceError):
        cp.bindings.receipt('logical')
    assert cp.reads == 1 and cp.replaces == 0
