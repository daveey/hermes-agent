"""Public refresh epochs use the original raw authority, never a model marker."""
import copy
import sqlite3
from pathlib import Path

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import AuthorityRefusal, PersistenceError, StoreUnavailable
from tests._fixtures.persistence_sqlite.conversation._store import prompt_refresh as legacy
from tests.persistence.aurora import test_cp_pure_transactions as pure

_SQLITE = sqlite3.connect
isolated_cp = pure.isolated_cp
owned_graph = pure.owned_graph


@pytest.fixture
def cp(owned_graph):
    state = owned_graph
    original = state.remote.transport.request
    def request(method, path, **kwargs):
        if method == 'GET' and path.startswith('/v1/sessions/'):
            return None  # a missing session never prevents original refresh epoch requests
        return original(method, path, **kwargs)
    state.remote.transport.request = request
    state.sessions = AuroraSessions(Context(state.remote.transport,
        ProfileScope(profile_dir=Path('/fixture'), name='not-an-owner'), False,
        coordination_owner=pure.Owner('a'*32, '/fixture')))
    return state


class Oracle:
    def __init__(self, conn):
        self.conn = conn

    def _read_one(self, sql, params):
        return self.conn.execute(sql, params).fetchone()

    def _execute_write(self, fn):
        with self.conn:
            return fn(self.conn)


def oracle(rows, sid, write=False):
    with _SQLITE(':memory:') as conn:
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in rows])
        holder = Oracle(conn)
        value = legacy.request_prompt_refresh(holder, sid) if write else legacy.prompt_refresh_epoch(holder, sid)
        return value, [dict(key=k, value=v) for k, v in conn.execute('SELECT key,value FROM state_meta ORDER BY rowid')]


@pytest.mark.parametrize('raw', [None, '', 'garbage', '  +12.7tail', '-11e9', '0x10', '１２', '\v\f\r\t 8',
    '9223372036854775808', '-9223372036854775809', '3\x0099', '9'*5000])
@pytest.mark.parametrize('write', [False, True])
def test_public_refresh_matches_actual_original_sqlite_cast_and_max(cp, raw, write):
    rows = [dict(key='unrelated', value='900'), dict(key='prompt_refresh.epoch', value=raw),
        dict(key='prompt_refresh.epoch:other', value='19'), dict(key='prompt_refresh.epoch:s', value='-5')]
    cp.snapshot['authority']['receipts'] = copy.deepcopy(rows)
    cp.snapshot['metadata']['entries'] = [dict(key='prompt_refresh.epoch', value='999999')]
    expected, changed = oracle(rows, 's', write)
    result = cp.sessions.request_prompt_refresh('s') if write else cp.sessions.prompt_refresh_epoch('s')
    assert result == expected
    assert cp.snapshot['authority']['receipts'] == changed
    assert cp.snapshot['metadata']['entries'] == [dict(key='prompt_refresh.epoch', value='999999')]
    assert cp.reads == 1 and cp.replaces == int(write)


@pytest.mark.parametrize('sid', [None, '', 'missing', 's\x00tail'])
def test_profile_and_absent_session_requests_preserve_original_scope_and_order(cp, sid):
    rows = [dict(key='prompt_refresh.epoch:old', value='4'), dict(key='prompt_refresh.epochXwrong',value='88')]
    cp.snapshot['authority']['receipts'] = copy.deepcopy(rows)
    expected, changed = oracle(rows, sid, True)
    assert cp.sessions.request_prompt_refresh(sid) == expected
    assert cp.snapshot['authority']['receipts'] == changed
    assert cp.sessions.prompt_refresh_epoch(sid or '') == expected


def test_empty_history_and_negative_history_are_not_wall_clock_epochs(cp):
    assert cp.sessions.prompt_refresh_epoch('absent') == 0
    assert cp.sessions.request_prompt_refresh() == 1
    cp.snapshot['authority']['receipts'] = [dict(key='prompt_refresh.epoch', value='-5')]
    assert cp.sessions.request_prompt_refresh('s') == -4
    assert cp.sessions.prompt_refresh_epoch('s') == -4


def test_readonly_refresh_reads_but_refuses_write_before_http(cp):
    ctx = cp.sessions._ctx
    sessions = AuroraSessions(Context(ctx.transport, ctx.scope, True, coordination_owner=ctx.coordination_owner))
    with pytest.raises(PersistenceError):
        sessions.request_prompt_refresh()
    assert cp.reads == 0 and cp.replaces == 0
    assert sessions.prompt_refresh_epoch('s') == 0


@pytest.mark.parametrize('write', [False, True])
def test_readiness_and_unknown_outcome_propagate_without_sqlite_or_replay(cp, write, monkeypatch):
    before = copy.deepcopy(cp.snapshot)
    def fail(method, path, **kwargs):
        cp.reads += 1
        raise StoreUnavailable('unknown CP outcome')
    monkeypatch.setattr(cp.remote.transport, 'request', fail)
    with pytest.raises(StoreUnavailable):
        cp.sessions.request_prompt_refresh() if write else cp.sessions.prompt_refresh_epoch('s')
    assert cp.reads == 1 and cp.replaces == 0 and cp.snapshot == before


def test_only_proven_revision_conflict_recomputes_after_concurrent_refresh(cp, monkeypatch):
    original = cp.remote.transport.request
    once = True
    def request(method, path, **kwargs):
        nonlocal once
        if path.endswith('/replace') and once:
            once = False
            cp.snapshot['authority']['receipts'] = [dict(key='prompt_refresh.epoch', value='10')]
            try:
                raise ControlPlaneError('conflict',status=409,detail='revision_conflict')
            except ControlPlaneError as exc:
                raise AuthorityRefusal('revision_conflict') from exc
        return original(method,path,**kwargs)
    monkeypatch.setattr(cp.remote.transport,'request',request)
    assert cp.sessions.request_prompt_refresh('s') == 11
    assert cp.reads == 2 and cp.replaces == 1


def test_committed_unknown_ack_is_never_replayed(cp, monkeypatch):
    original = cp.remote.transport.request
    def request(method,path,**kwargs):
        result = original(method,path,**kwargs)
        if path.endswith('/replace'):
            raise StoreUnavailable('committed but response lost')
        return result
    monkeypatch.setattr(cp.remote.transport,'request',request)
    with pytest.raises(StoreUnavailable):
        cp.sessions.request_prompt_refresh('s')
    assert cp.reads == 1 and cp.replaces == 1
    assert cp.snapshot['authority']['receipts'] == [dict(key='prompt_refresh.epoch:s',value='1')]


@pytest.mark.parametrize('reason', ['not_ready', 'owner_mismatch', 'storage_unavailable'])
@pytest.mark.parametrize('write', [False, True])
def test_unprovisioned_domains_and_owner_errors_never_initialize_or_replay(cp, reason, write):
    cp.read_reply = (409, {'detail': {'reason': reason}})
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PersistenceError):
        cp.sessions.request_prompt_refresh() if write else cp.sessions.prompt_refresh_epoch('s')
    assert cp.snapshot == before and cp.reads == 1 and cp.replaces == 0


def test_refresh_preserves_every_other_domain_and_increments_only_original_four_clocks(cp):
    cp.snapshot['authority']['epochs'] = [dict(singleton=1,epoch=7,instance_id='owner')]
    cp.snapshot['metadata']['entries'] = [dict(key='unrelated',value='raw text')]
    before = copy.deepcopy(cp.snapshot)
    assert cp.sessions.request_prompt_refresh('s') == 1
    after = copy.deepcopy(cp.snapshot)
    after['authority']['receipts'] = before['authority']['receipts']
    after['revisions'] = before['revisions']
    assert after == before
    assert cp.snapshot['revisions'] == {key:value+1 for key,value in before['revisions'].items()}
