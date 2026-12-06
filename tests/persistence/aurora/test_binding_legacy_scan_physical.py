"""Original legacy scan candidates and marks in one physical-owner read."""
import copy
import sqlite3

import pytest

from persistence.authority.vocabulary import LEGACY_LOCAL_SOURCES, NOT_CLIENT_LABELS, OwnerRule
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction
from persistence.core.errors import PersistenceError
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.local_migration import LEGACY_PREFIX
from tests.persistence.aurora import test_runtime_pending_ledger as pending

_oracle_connect = sqlite3.connect
isolated_cp = pending.isolated_cp
cp = pending.cp
RULE = OwnerRule('uid:42', frozenset({'example-login'}), frozenset({'telegram', 'custom-messenger'}))


def row(sid='sid', source='cli', **fields):
    return dict(id=sid, source=source, session_key=None, chat_id=None, origin_json=None) | fields


def binding(cp, *, readonly=False):
    ctx = Context(cp.transport, cp.ctx.scope, readonly, coordination_owner=cp.ctx.coordination_owner)
    tx = GraphTransaction(CoordinationClient(ctx.transport, ctx.coordination_owner), read_only=readonly)
    return CPBindings(tx, ctx)


def scan(cp, **kwargs):
    try:
        value = binding(cp, **kwargs).legacy_adoption_scan(RULE)
        return {'ids': value.session_ids, 'marked': value.marked}
    except PersistenceError as exc:
        return {'error': type(exc).__name__}


@pytest.mark.parametrize('readonly', [False, True])
def test_candidates_marks_literal_keys_and_public_owner_operation(cp, readonly):
    cp.reply = {'sessions': [row('later'), row('first', 'mobile')],
                'keys': [POLICY_PREFIX+'a\x00suffix', LEGACY_PREFIX+'legacy', 'unrelated', POLICY_PREFIX+'']}
    assert scan(cp, readonly=readonly) == {'ids': ('later', 'first'), 'marked': frozenset({'a\x00suffix', 'legacy', ''})}
    assert cp.requests == [('/v1/coordination/runtime/sessions/legacy-adoption-scan', {
        'install_id': 'a'*32, 'profile_home': '/fixture'}, 'Bearer owned-fixture')]


@pytest.mark.parametrize('source', sorted(LEGACY_LOCAL_SOURCES))
def test_local_sources_remain_candidates_even_with_routes(cp, source):
    cp.reply = {'sessions': [row(source=source, session_key='route', chat_id='chat', origin_json='{}')], 'keys': []}
    assert scan(cp) == {'ids': ('sid',), 'marked': frozenset()}


@pytest.mark.parametrize('source', sorted(NOT_CLIENT_LABELS | RULE.messaging_labels))
def test_automation_messaging_and_nonclient_labels_are_not_candidates(cp, source):
    cp.reply = {'sessions': [row(source=source)], 'keys': []}
    assert scan(cp) == {'ids': (), 'marked': frozenset()}


@pytest.mark.parametrize('source', ['mobile', 'ios', '', ' CLI ', 'CLI', '🌊', None])
@pytest.mark.parametrize('field,value', [('session_key', None), ('chat_id', ''), ('origin_json', ' '),
                                     ('session_key', '0'), ('chat_id', '\x00'), ('origin_json', '{}')])
def test_routeless_sql_predicate_not_truthiness_or_client_label_normalization(cp, source, field, value):
    candidate = row(source=source, **{field: value})
    cp.reply = {'sessions': [candidate], 'keys': []}
    wanted = source is not None and value in (None, '')
    assert scan(cp) == {'ids': ('sid',) if wanted else (), 'marked': frozenset()}


@pytest.mark.parametrize('reply', [{}, {'sessions': [], 'keys': [], 'extra': None},
    {'sessions': [row(), row()], 'keys': []}, {'sessions': [], 'keys': [1]},
    {'sessions': [row(id='')], 'keys': []}, {'sessions': [row(chat_id=False)], 'keys': []},
    {'sessions': [dict(row(), hidden=True)], 'keys': []}, {'sessions': [], 'keys': ['x', 'x']}])
def test_bad_snapshot_never_becomes_an_empty_scan(cp, reply):
    cp.reply = reply
    assert 'error' in scan(cp)
    assert len(cp.requests) == 1


@pytest.mark.parametrize('http,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'),
    (409, 'revision_conflict'), (503, 'storage_unavailable')])
def test_unknown_or_readiness_refusals_never_fall_back_or_retry(cp, http, reason):
    cp.status, cp.reply = http, {'detail': {'reason': reason}}
    assert 'error' in scan(cp)
    assert len(cp.requests) == 1


def test_noninitializing_empty_and_fresh_scans(cp):
    cp.reply = {'sessions': [], 'keys': []}
    assert scan(cp) == {'ids': (), 'marked': frozenset()}
    cp.reply = {'sessions': [row()], 'keys': [POLICY_PREFIX+'sid']}
    assert scan(cp) == {'ids': ('sid',), 'marked': frozenset({'sid'})}
    assert len(cp.requests) == 2


def test_closed_graph_handle_refuses_before_http(cp):
    repo = binding(cp)
    repo._transaction.close()
    with pytest.raises(PersistenceError):
        repo.legacy_adoption_scan(RULE)
    assert cp.requests == []


def test_original_sqlite_complete_selection_oracle(cp):
    # The original callback is used ONLY as a test oracle, never a production evaluator.
    from persistence.sqlite.authority._local import legacy_adoption_scan
    from contextlib import contextmanager
    conn = _oracle_connect(':memory:')
    conn.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,session_key TEXT,chat_id TEXT,origin_json TEXT,started_at REAL)')
    conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
    values = [row('nul', 'mobile', origin_json='\x00'), row('empty', ''), row('null', None),
              row('gui', 'gui', chat_id='routed'), row('mobile', 'mobile'), row('foreign', 'telegram')]
    keys = [POLICY_PREFIX+'x\x00suffix', LEGACY_PREFIX+'y', POLICY_PREFIX.upper()+'upper', 'unrelated']
    for n, value in enumerate(values):
        conn.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?)', (*value.values(), n))
    conn.executemany('INSERT INTO state_meta VALUES(?,NULL)', [(key,) for key in keys])
    class Oracle:
        @contextmanager
        def _read_ctx(self):
            yield conn
    try:
        expected_ids, expected_marks = legacy_adoption_scan(Oracle(), RULE)
    finally:
        conn.close()
    cp.reply = {'sessions': copy.deepcopy(values), 'keys': keys}
    assert scan(cp) == {'ids': tuple(expected_ids), 'marked': frozenset(expected_marks)}


def test_dead_cp_cannot_touch_sqlite_or_any_home_file(cp, tmp_path, monkeypatch):
    def veto(*args, **kwargs):
        pytest.fail('SQLite forbidden including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    transport = pending.AuroraTransport(client=pending.ControlPlaneClient('http://127.0.0.1:4', token='fixture', timeout=0.2))
    ctx = Context(transport, cp.ctx.scope, False, coordination_owner=cp.ctx.coordination_owner)
    tx = GraphTransaction(CoordinationClient(transport, ctx.coordination_owner), read_only=False)
    before = sorted(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            CPBindings(tx, ctx).legacy_adoption_scan(RULE)
        assert sorted(tmp_path.rglob('*')) == before
    finally:
        transport.close()
