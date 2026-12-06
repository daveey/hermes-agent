"""Real public message boundary reads use the original durable peer clock, not session projections."""
import copy
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.conversation.messages import ConversationPeer
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    original = owned_graph.remote.transport.request
    owned_graph.generations = dict(revision=17, generations=[])
    def request(method, path, **kwargs):
        if path == '/v1/coordination/authority/generations/read':
            result = original(method, path, **kwargs)
            return copy.deepcopy(owned_graph.generations) if owned_graph.read_reply is None else result
        return original(method, path, **kwargs)
    monkeypatch.setattr(owned_graph.remote.transport, 'request', request)
    owned_graph.messages = AuroraMessages(Context(owned_graph.remote.transport,
        ProfileScope(profile_dir=Path('/fixture'), name='irrelevant-label'), True,
        coordination_owner=Owner('a'*32, '/fixture')))
    return owned_graph


def outcome(call):
    try:
        return 'ok', call()
    except PersistenceError as exc:
        return 'refused', type(exc).__name__


@pytest.mark.parametrize('value', [None, -(2**63), -1, 0, 1, 2**53+1, 2**63-1])
@pytest.mark.parametrize('source,key', [('cli','key'), ('telegram','same-key'), ('api_server','same-key'),
    ('source\x00suffix','key\x00suffix'), ('🌊','é')])
def test_original_peer_clock_read_matches_sqlite_even_without_sessions(cp, value, source, key):
    with _SQLITE(':memory:') as conn:
        conn.execute('CREATE TABLE conversation_generations(source TEXT,session_key TEXT,generation INTEGER,PRIMARY KEY(source,session_key))')
        if value is not None:
            cp.generations['generations'].append(dict(source=source,session_key=key,generation=value))
            conn.execute('INSERT INTO conversation_generations VALUES(?,?,?)',(source,key,value))
        row = conn.execute('SELECT generation FROM conversation_generations WHERE source=? AND session_key=?',(source,key)).fetchone()
        expected = row[0] if row is not None and row[0] > 0 else None
    # A label or another source's generation must not authorize a peer.
    cp.generations['generations'].append(dict(source=source+'other',session_key=key,generation=999))
    before = copy.deepcopy(cp.snapshot)
    assert outcome(lambda: cp.messages.latest_conversation_boundary(ConversationPeer(key,source))) == ('ok',expected)
    assert cp.snapshot == before and cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('source,key', [('', 'key'), ('cli',''), ('','')])
def test_empty_peer_components_return_none_without_any_remote_or_sqlite_open(cp, source, key):
    assert outcome(lambda: cp.messages.latest_conversation_boundary(ConversationPeer(key,source))) == ('ok',None)
    assert cp.requests == []


@pytest.mark.parametrize('bad', [None, {}, dict(revision=True,generations=[]), dict(revision=-1,generations=[]),
    dict(revision=2**63,generations=[]), dict(revision=0,generations=None),
    dict(revision=0,generations=[dict(source='cli',session_key='key',generation=True)]),
    dict(revision=0,generations=[dict(source='cli',session_key='key',generation=2**63)]),
    dict(revision=0,generations=[dict(source='cli',session_key='key',generation=1)]*2),
    dict(revision=0,generations=[dict(source=None,session_key='key',generation=1)])])
def test_malformed_wire_refuses_instead_of_empty_or_projected_generation(cp,bad):
    cp.generations = bad
    result = outcome(lambda: cp.messages.latest_conversation_boundary(ConversationPeer('key','cli')))
    assert result[0] == 'refused' and cp.reads == 1 and cp.replaces == 0


@pytest.mark.parametrize('status,reason', [(409,'owner_mismatch'),(409,'storage_unavailable'),(503,'unavailable'),(0,'')])
def test_dead_unready_or_unknown_cp_outcome_is_one_read_no_fallback(cp,status,reason):
    cp.read_reply = status, {'detail':{'reason':reason}}
    with pytest.raises(PersistenceError):
        cp.messages.latest_conversation_boundary(ConversationPeer('key','cli'))
    assert cp.reads == 1 and cp.replaces == 0


def test_closed_transport_refuses_and_absent_physical_owner_never_uses_label(cp):
    ctx = Context(cp.remote.transport, cp.messages._ctx.scope, True)
    with pytest.raises(PersistenceError):
        AuroraMessages(ctx).latest_conversation_boundary(ConversationPeer('key','cli'))
    assert cp.requests == []
    cp.remote.transport.close()
    with pytest.raises(PersistenceError):
        cp.messages.latest_conversation_boundary(ConversationPeer('key','cli'))
    assert cp.requests == []
