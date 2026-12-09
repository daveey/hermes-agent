"""Read-only public restore/adoptability against the actual SQLite oracle."""
import copy
import json

import pytest

from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.authority._local import adoptable_compression
from persistence.authority.receipt_codec import receipt_of, with_adopted_compression
from tests._fixtures.persistence_sqlite.conversation._store.local_lineage import validate_local_lineage
from tests.persistence.aurora import test_binding_original_cells as original

owned_graph = original.owned_graph
isolated_cp = original.isolated_cp
base_cp = original.cp
PATH = '/v1/coordination/runtime/sessions/original-cells/adoption/read'


@pytest.fixture
def cp(base_cp, monkeypatch):
    state = base_cp
    state.sessions[1]['end_reason'] = 'compression'
    state.sessions.append(original.row('tip', parent_session_id='child', session_key='route'))
    for row in state.sessions:
        row.update(chat_id=state.receipt.session_id, user_id='human')
    state.routing = [dict(scope='',session_key='route',entry_json='{"session_id":"wrong","session_id":"child","keep":1}')]
    prior = state.remote.transport.request

    def request(method, path, **kwargs):
        if path != PATH:
            return prior(method,path,**kwargs)
        body = dict(kwargs['body'])
        state.original_target = body.pop('session_id')
        result = prior(method,path,**(kwargs | {'body':body}))
        if state.read_reply is not None:
            return result
        return copy.deepcopy(state.original_override if state.original_override is not None else dict(
            sessions=[{k:original.tagged(v) for k,v in row.items()} for row in state.sessions],
            messages=[dict(session_id=r['session_id'],timestamp=original.tagged(r['timestamp'])) for r in state.messages],
            receipts=state.receipts,routing=state.routing))

    monkeypatch.setattr(state.remote.transport,'request',request)
    return state


def oracle(cp, restore=False):
    with original._SQLITE(':memory:') as conn:
        conn.row_factory = original.sqlite3.Row
        columns = tuple(cp.sessions[0])
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,parent_session_id TEXT,end_reason TEXT,model_config TEXT,source TEXT,'
                     'created_source TEXT,session_key TEXT,ended_at,started_at,last_activity_at,chat_id TEXT,user_id TEXT)')
        conn.execute('CREATE TABLE messages(session_id TEXT,timestamp)')
        conn.execute('CREATE INDEX idx_messages_session ON messages(session_id)')
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        conn.execute('CREATE TABLE gateway_routing(scope TEXT,session_key TEXT,entry_json TEXT)')
        conn.executemany('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',[tuple(row[k] for k in columns) for row in cp.sessions])
        conn.executemany('INSERT INTO messages VALUES(?,?)',[tuple(row.values()) for row in cp.messages])
        conn.executemany('INSERT INTO state_meta VALUES(?,?)',[tuple(row.values()) for row in cp.receipts])
        conn.executemany('INSERT INTO gateway_routing VALUES(?,?,?)',[tuple(row.values()) for row in cp.routing])
        receipt = receipt_of(cp.receipt)
        candidate = adoptable_compression(conn,receipt)
        if not restore:
            return candidate is not None
        if candidate is not None:
            receipt = with_adopted_compression(receipt,candidate[0])
        validate_local_lineage(conn,receipt)
        return receipt


def test_public_adoptable_and_restorable_reobserve_once_each_without_writes(cp):
    before = copy.deepcopy(cp.snapshot)
    assert oracle(cp)
    assert cp.bindings.compression_adoptable(cp.receipt) is True
    expected = oracle(cp,restore=True)
    restored = cp.bindings.restorable(cp.receipt)
    assert receipt_of(restored) == expected
    assert restored.current_target == 'tip' and cp.receipt.current_target == 'child'
    assert cp.original_target == cp.receipt.session_id
    assert cp.reads == 2 and cp.replaces == 0 and cp.snapshot == before
    assert all(path == PATH for path,body in cp.requests)


@pytest.mark.parametrize('field,value',[('chat_id','foreign'),('user_id','foreign'),('session_key','foreign'),('chat_id',None),('user_id','')])
def test_original_child_identity_not_projection_or_binding_target(cp,field,value):
    cp.sessions[-1][field] = value
    assert oracle(cp) is False
    assert cp.bindings.compression_adoptable(cp.receipt) is False
    with pytest.raises(PersistenceError):
        cp.bindings.restorable(cp.receipt)
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('route',[[],[dict(scope='other',session_key='route',entry_json='{"session_id":"child"}')],
    [dict(scope='',session_key='route',entry_json='{"session_id":"other"}')]])
def test_missing_or_moved_original_route_cannot_adopt(cp,route):
    cp.routing = route
    assert oracle(cp) is False
    assert cp.bindings.compression_adoptable(cp.receipt) is False
    with pytest.raises(PersistenceError):
        cp.bindings.restorable(cp.receipt)


def test_cycle_back_into_prior_lineage_is_not_adoptable(cp):
    cp.sessions[-1]['id'] = cp.receipt.session_id
    cp.sessions.pop(0)
    assert oracle(cp) is False
    assert cp.bindings.compression_adoptable(cp.receipt) is False


def test_unbounded_chain_does_not_stop_at_one_legacy_batch(cp):
    for index in range(120):
        cp.sessions[-1]['end_reason'] = 'compression'
        cp.sessions.append(original.row(f'next-{index}',parent_session_id=cp.sessions[-1]['id'],session_key='route',
            chat_id=cp.receipt.session_id,user_id='human'))
    assert oracle(cp)
    assert cp.bindings.compression_adoptable(cp.receipt)
    assert receipt_of(cp.bindings.restorable(cp.receipt)) == oracle(cp,restore=True)


@pytest.mark.parametrize('status,payload',[(409,{'detail':{'reason':'storage_unavailable'}}),(503,{'detail':'dead CP'}),(0,b''),(200,{})])
@pytest.mark.parametrize('operation',['compression_adoptable','restorable'])
def test_unknown_or_unready_read_never_replays_or_falls_back(cp,status,payload,operation):
    cp.read_reply = status,payload
    with pytest.raises(PersistenceError):
        getattr(cp.bindings,operation)(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


def test_legacy_missing_identity_does_not_mean_unadoptable_empty(cp):
    for row in cp.sessions:
        row.pop('chat_id');row.pop('user_id')
    with pytest.raises(PersistenceError):
        cp.bindings.compression_adoptable(cp.receipt)
    assert cp.reads == 1


def test_readonly_and_closed_handles(cp):
    cp.transaction.read_only = True
    assert cp.bindings.compression_adoptable(cp.receipt)
    assert cp.bindings.restorable(cp.receipt).current_target == 'tip'
    cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.bindings.compression_adoptable(cp.receipt)
    assert cp.reads == 2

@pytest.mark.parametrize('raw', ['null','[]','"str"','{bad','{"session_id":null}'])
def test_invalid_raw_route_is_refused_or_not_adoptable_without_write(cp,raw):
    cp.routing[0]['entry_json'] = raw
    if raw in ('null','{"session_id":null}'):
        assert cp.bindings.compression_adoptable(cp.receipt) is False
    else:
        with pytest.raises(PersistenceError):
            cp.bindings.compression_adoptable(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('which', ['sessions','routing'])
def test_duplicate_physical_rows_refuse_instead_of_last_value(cp,which):
    getattr(cp,which).append(copy.deepcopy(getattr(cp,which)[-1]))
    with pytest.raises(PersistenceError):
        cp.bindings.compression_adoptable(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0


def test_no_untracked_child_is_valid_readonly_restore(cp):
    cp.sessions.pop()
    cp.sessions[-1]['end_reason'] = None
    assert oracle(cp) is False
    assert cp.bindings.compression_adoptable(cp.receipt) is False
    assert receipt_of(cp.bindings.restorable(cp.receipt)) == oracle(cp,restore=True)
    assert cp.reads == 2 and cp.replaces == 0


def test_identity_fields_are_typed_original_text_not_blob(cp):
    cp.sessions[-1]['chat_id'] = b'logical'
    with pytest.raises(PersistenceError):
        cp.bindings.compression_adoptable(cp.receipt)
    assert cp.reads == 1 and cp.replaces == 0

def test_restorable_returns_validated_copy_not_refusal_for_qualified_successor(cp):
    try:
        outcome = cp.bindings.restorable(cp.receipt)
    except PersistenceError as exc:
        outcome = exc
    assert not isinstance(outcome, PersistenceError), f'qualified restore refused: {outcome}'
    assert outcome.current_target == 'tip'
    assert cp.reads == 1 and cp.replaces == 0
