"""Physical session stamps, not binding-target projections, own lineage reads."""
import copy
import json
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import PersistenceError
from persistence.authority.metadata_keys import POLICY_PREFIX
from tests._fixtures.persistence_sqlite.conversation._store.local import local_lineage_owner, local_conversation_ids
from persistence.authority.metadata_keys import LEGACY_PREFIX
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    state = owned_graph
    original = state.remote.transport.request
    state.lineage = dict(session={'chat_id': 'logical'}, receipts=[dict(key=POLICY_PREFIX+'logical',
        value=json.dumps({'lineage': ['logical', 'segment']}))])

    def request(method, path, **kwargs):
        if path == '/v1/coordination/runtime/sessions/lineage/read':
            # The fixture TCP server only admits owner + no arbitrary arguments.
            body = dict(kwargs['body'])
            state.lineage_requested = body.pop('session_id')
            state.marks_requested = body.pop('marks_session_id')
            kwargs['body'] = body
            result = original(method, path, **kwargs)
            return copy.deepcopy(state.lineage) if state.read_reply is None else result
        return original(method, path, **kwargs)

    monkeypatch.setattr(state.remote.transport, 'request', request)
    client = CoordinationClient(state.remote.transport, Owner('a'*32, '/fixture'))
    state.transaction = GraphTransaction(client, read_only=False)
    ctx = Context(state.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='unrelated-label'),
                  False, coordination_owner=client.owner)
    state.bindings = CPBindings(state.transaction, ctx)
    state.snapshot['authority']['targets'] = [dict(session_id='segment', owner_id='wrong-projection',
        source='cli', route='route', title=None, parent_session_id=None, started_at=1., ended_at=None, end_reason=None)]
    return state


def oracle(cp, sid):
    with _SQLITE(':memory:') as conn:
        conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,chat_id TEXT)')
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        if cp.lineage['session'] is not None:
            conn.execute('INSERT INTO sessions VALUES(?,?)', (sid, cp.lineage['session']['chat_id']))
        conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in cp.lineage['receipts']])
        return local_lineage_owner(conn, sid), local_conversation_ids(conn, sid)


@pytest.mark.parametrize('chat', [None, '', 'segment', 'logical', 'wrong', 'logical\x00tail'])
@pytest.mark.parametrize('raw', [None, '{bad', '[]', 'null', '{}', '{"lineage":"segment"}',
    '{"lineage":["logical","segment",3,"segment",null]}',
    '{"lineage":["segment"],"lineage":["other"]}', '{"lineage":["logical","segment"]}'])
def test_original_owner_and_conversation_reads_match_sqlite_oracle(cp, chat, raw):
    cp.lineage['session']['chat_id'] = chat
    cp.lineage['receipts'][0]['value'] = raw
    owner, ids = oracle(cp, 'segment')
    before = copy.deepcopy(cp.snapshot)
    assert cp.bindings.lineage_owner('segment') == owner
    assert cp.bindings.conversation_ids('segment') == ids
    assert cp.snapshot == before and cp.replaces == 0
    assert cp.reads == 2
    assert cp.lineage_requested == 'segment'


def test_absent_session_cannot_be_owned_by_scanning_unrelated_receipt(cp):
    cp.lineage['session'] = None
    assert cp.bindings.lineage_owner('segment') == 'segment'
    assert cp.bindings.conversation_ids('segment') == ['segment']
    assert cp.reads == 2 and cp.replaces == 0


@pytest.mark.parametrize('policy,legacy', [(False, False), (True, False), (False, True), (True, True)])
def test_marks_use_literal_presence_and_same_cut_for_optional_owner(cp, policy, legacy):
    cp.lineage['receipts'] += [dict(key=prefix+'mark', value=None)
        for prefix, present in ((POLICY_PREFIX, policy), (LEGACY_PREFIX, legacy)) if present]
    marks = cp.bindings.binding_marks('mark', lineage_of='segment')
    assert (marks.policy, marks.legacy, marks.lineage_owner) == (policy, legacy, 'logical' if policy or legacy else None)
    assert cp.reads == 1 and cp.replaces == 0
    assert cp.lineage_requested == 'segment'


def test_marks_without_lineage_do_not_invent_a_lookup_subject(cp):
    cp.lineage['receipts'].append(dict(key=POLICY_PREFIX+'mark', value=None))
    marks = cp.bindings.binding_marks('mark')
    assert marks.policy and marks.lineage_owner is None
    assert cp.lineage_requested is None and cp.marks_requested == 'mark'
    assert cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('verb', [lambda b: b.lineage_owner('segment'), lambda b: b.conversation_ids('segment'),
    lambda b: b.binding_marks('mark', lineage_of='segment')])
@pytest.mark.parametrize('status,reason', [(409, 'owner_mismatch'), (409, 'storage_unavailable'), (503, 'unavailable'), (0, '')])
def test_refusal_or_unknown_read_never_falls_back_or_retries(cp, verb, status, reason):
    cp.read_reply = status, {'detail': {'reason': reason}}
    with pytest.raises(PersistenceError):
        verb(cp.bindings)
    assert cp.reads == 1 and cp.replaces == 0


def test_readonly_and_closed_handle(cp):
    cp.transaction.read_only = True
    assert cp.bindings.lineage_owner('segment') == 'logical'
    cp.transaction.close()
    with pytest.raises(PersistenceError):
        cp.bindings.lineage_owner('segment')
    assert cp.reads == 1


@pytest.mark.parametrize('bad', [None, {}, {'session': [], 'receipts': []},
    {'session': {'chat_id': 3}, 'receipts': []}, {'session': None, 'receipts': [{'key': 'x', 'value': 3}]},
    {'session': None, 'receipts': [{'key': 'x', 'value': None}]*2}])
def test_malformed_observation_refuses_not_empty_success(cp, bad):
    cp.lineage = bad
    with pytest.raises(PersistenceError):
        cp.bindings.lineage_owner('segment')
    assert cp.reads == 1 and cp.replaces == 0
