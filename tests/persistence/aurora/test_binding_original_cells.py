"""Real public physical lineage validation: original cells, not receipt shape."""
import base64
import copy
import json
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.authority.bindings import local_session_id
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import PersistenceError
from persistence.authority.receipt_codec import binding_record, receipt_of
from tests._fixtures.persistence_sqlite.conversation._store.local_lineage import validate_local_lineage
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp
PATH = '/v1/coordination/runtime/sessions/original-cells/read'


def tagged(value):
    if value is None:
        return ['null', None]
    if type(value) is str:
        return ['text', value]
    if type(value) is int:
        return ['integer', str(value)]
    if type(value) is float:
        return ['real', value.hex()]
    return ['blob', base64.b64encode(value).decode('ascii')]


def row(sid, **changes):
    return dict(id=sid, parent_session_id=None, end_reason=None, model_config=None,
                source='cli', created_source=None, session_key=None, ended_at=None,
                started_at=1700000000., last_activity_at=None) | changes


@pytest.fixture
def cp(owned_graph, monkeypatch):
    state = owned_graph
    sid = local_session_id('profile', 'human', 'request')
    state.receipt = binding_record(dict(profile_id='profile', principal_id='human', request_id='request',
        session_id=sid, route='route', entry=dict(session_id='child'), policy={}, lineage=[sid, 'child']))
    state.sessions = [row(sid, end_reason='session_reset'),
                      row('child', parent_session_id=sid, model_config=json.dumps({'_reset_from': sid}))]
    state.messages, state.receipts, state.original_override = [], [], None
    state.original_target = None
    original = state.remote.transport.request

    def request(method, path, **kwargs):
        if path == PATH:
            body = dict(kwargs['body'])
            state.original_target = body.pop('session_id')
            kwargs['body'] = body
            result = original(method, path, **kwargs)
            if state.read_reply is not None:
                return result
            return copy.deepcopy(state.original_override if state.original_override is not None else dict(
                sessions=[{key: tagged(value) for key, value in item.items()} for item in state.sessions],
                messages=[dict(session_id=item['session_id'], timestamp=tagged(item['timestamp'])) for item in state.messages],
                receipts=state.receipts))
        return original(method, path, **kwargs)

    monkeypatch.setattr(state.remote.transport, 'request', request)
    client = CoordinationClient(state.remote.transport, Owner('a'*32, '/fixture'))
    state.transaction = GraphTransaction(client, read_only=False)
    ctx = Context(state.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='not-an-owner'),
                  False, coordination_owner=client.owner)
    state.bindings = CPBindings(state.transaction, ctx)
    return state


def oracle(cp):
    with _SQLITE(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,parent_session_id TEXT,end_reason TEXT,'
                     'model_config TEXT,source TEXT,created_source TEXT,session_key TEXT,ended_at,'
                     'started_at,last_activity_at)')
        conn.execute('CREATE TABLE messages(session_id TEXT,timestamp)')
        conn.execute('CREATE INDEX idx_messages_session ON messages(session_id)')
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        conn.executemany('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?)', [tuple(item.values()) for item in cp.sessions])
        conn.executemany('INSERT INTO messages VALUES(?,?)', [tuple(item.values()) for item in cp.messages])
        conn.executemany('INSERT INTO state_meta VALUES(?,?)', [tuple(item.values()) for item in cp.receipts])
        try:
            return validate_local_lineage(conn, receipt_of(cp.receipt))
        except (PersistenceError, ValueError, AttributeError, TypeError):
            return None


def test_public_validation_observes_originals_once_and_writes_nothing(cp):
    before = copy.deepcopy(cp.snapshot)
    assert oracle(cp) == 'child'
    assert cp.bindings.validate_lineage(cp.receipt) == 'child'
    assert cp.original_target == cp.receipt.session_id
    assert cp.reads == 1 and cp.replaces == 0 and cp.snapshot == before


@pytest.mark.parametrize('change', [dict(parent_session_id='wrong'), dict(model_config='{}'),
    dict(model_config='{bad'), dict(model_config='null'), dict(model_config='[]'),
    dict(model_config='{"_reset_from":null}'), dict(model_config='{"_reset_from":4}')])
def test_public_invalid_reset_cannot_pass_structural_receipt_check(cp, change):
    cp.sessions[1].update(change)
    assert oracle(cp) is None
    with pytest.raises(PersistenceError, match='storage_unavailable'):
        cp.bindings.validate_lineage(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('raw', ['{"_reset_from":"wrong","_reset_from":%s}',
                                '{"_reset_from":%s,"_reset_from":"wrong"}'])
def test_public_reset_uses_original_python_last_duplicate_not_jsonb(cp, raw):
    cp.sessions[1]['model_config'] = raw % json.dumps(cp.receipt.session_id)
    expected = oracle(cp)
    if expected is None:
        with pytest.raises(PersistenceError):
            cp.bindings.validate_lineage(cp.receipt)
    else:
        assert cp.bindings.validate_lineage(cp.receipt) == expected
    assert cp.reads == 1 and cp.replaces == 0


def test_public_untracked_successor_refuses_instead_of_returning_stale_tip(cp):
    cp.sessions[1].update(end_reason='compression')
    cp.sessions.append(row('grandchild', parent_session_id='child'))
    assert oracle(cp) is None
    with pytest.raises(PersistenceError):
        cp.bindings.validate_lineage(cp.receipt)


@pytest.mark.parametrize('payload', [{}, {'sessions': [], 'messages': [], 'receipts': []},
    {'sessions': 'not-rows', 'messages': [], 'receipts': []},
    {'sessions': [], 'messages': [], 'receipts': [{'key': 'a', 'value': None}, {'key': 'a', 'value': 'duplicate'}]}])
def test_public_invalid_original_cut_never_uses_graph_fallback(cp, payload):
    cp.original_override = payload
    with pytest.raises(PersistenceError):
        cp.bindings.validate_lineage(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('cell', [['integer', '01'], ['integer', str(2**63)], ['real', 'nan'],
    ['real', '1.0'], ['blob', '!'], ['null', ''], ['unknown', 'x'], ['text', False]])
def test_public_bad_epoch_spelling_refuses(cp, cell):
    cp.original_override = dict(sessions=[{key: tagged(value) for key,value in item.items()} for item in cp.sessions],
        messages=[dict(session_id='child', timestamp=cell)], receipts=[])
    with pytest.raises(PersistenceError):
        cp.bindings.validate_lineage(cp.receipt)


@pytest.mark.parametrize('status,payload', [(409, {'detail': {'reason': 'storage_unavailable'}}),
    (503, {'detail': 'dead CP'}), (0, b''), (200, {})])
def test_public_unknown_read_never_replays_or_uses_sqlite(cp, status, payload):
    cp.read_reply = status, payload
    with pytest.raises(PersistenceError):
        cp.bindings.validate_lineage(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


def test_readonly_public_handle_and_closed_handle(cp):
    cp.transaction.read_only = True
    assert cp.bindings.validate_lineage(cp.receipt) == 'child'
    cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.bindings.validate_lineage(cp.receipt)
    assert cp.reads == 1


@pytest.mark.parametrize('swap', [False, True])
def test_public_compression_selection_retains_exact_epoch_order(cp, swap):
    from dataclasses import replace

    cp.sessions[1].update(end_reason='compression')
    first, second = (float.fromhex('0x1.954fc40000001p+30'), float.fromhex('0x1.954fc40000002p+30'))
    if swap:
        first, second = second, first
    cp.sessions += [row('a', parent_session_id='child', started_at=first),
                    row('z', parent_session_id='child', started_at=second)]
    tip = 'a' if swap else 'z'
    cp.receipt = replace(cp.receipt, entry=dict(session_id=tip), lineage=(*cp.receipt.lineage, tip))
    assert oracle(cp) == tip
    assert cp.bindings.validate_lineage(cp.receipt) == tip
    assert cp.reads == 1 and cp.replaces == 0
