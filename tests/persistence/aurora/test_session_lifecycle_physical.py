"""Real public lifecycle callers carry the immutable physical epoch, never SQLite."""
import copy
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError, StoreUnavailable
from tests.persistence.aurora import test_transcript_replace_physical as helpers


class Transport:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.reply = dict(updated=True, session=dict(identity=dict(id='session'), metadata=dict(git_metadata_generation=3)))
        self.epoch = 7
        with helpers.database() as conn:
            conn.execute("UPDATE messages SET session_id='session' WHERE session_id='root'")
            conn.execute("UPDATE sessions SET id='session',cwd='/workspace',git_metadata_generation=2 WHERE id='root'")
            sessions,messages=helpers.rows(conn)
        self.state=SimpleNamespace(sessions=sessions,messages=messages,sequence=19,
            workers={k:[] for k in ('executions','receipts','turn_leases','compression_locks','handoffs')},native_lease=None,
            revisions=dict(metadata=2,authority=3,ledger=4,workers=5))

    def request(self, method, path, **kwargs):
        self.calls.append((method,path,copy.deepcopy(kwargs)))
        if self.failure == path:
            raise StoreUnavailable('owned CP refusal')
        if path == '/v1/coordination/runtime/latest':
            return dict(epoch=self.epoch, revision=9, instance_id='owner')
        if path == helpers.PATH+'session/read':
            session = helpers.wire(self.state)['transcript']['original']['sessions'][0]
            return dict(session=session, revisions=copy.deepcopy(self.state.revisions), cut=helpers.old.digest(session))
        if path == helpers.PATH+'session/patch':
            return dict(revisions=self.state.revisions | dict(authority=self.state.revisions['authority']+1))
        return copy.deepcopy(self.reply)


@pytest.fixture
def caller(monkeypatch):
    def no_sqlite(*args, **kwargs):
        raise AssertionError('No persistent or memory SQLite is permitted')
    monkeypatch.setattr(sqlite3, 'connect', no_sqlite)
    transport = Transport()
    ctx = Context(transport, ProfileScope(profile_dir=Path('/fixture'), name='not-owner'), False,
        coordination_owner=Owner('a'*32, '/fixture'))
    return AuroraSessions(ctx), transport


def invoke(sessions, operation):
    if operation == 'end':
        return sessions.end('session', 'done')
    if operation == 'cwd':
        return sessions.update_cwd('session','/workspace')
    return sessions.publish_git_metadata('session','/workspace',3,git_branch='main')


@pytest.mark.parametrize('operation', ['end','cwd','git_metadata'])
def test_public_lifecycle_fences_physical_owner_not_profile_label(caller, operation):
    sessions, transport = caller
    if operation=='git_metadata':transport.state.sessions[0]['git_metadata_generation']=3
    result = invoke(sessions,operation)
    assert result == {'end':None,'cwd':3,'git_metadata':True}[operation]
    if operation!='end':
        assert [path for _,path,_ in transport.calls]==['/v1/coordination/runtime/latest',helpers.PATH+'session/read',helpers.PATH+'session/patch']
        body=transport.calls[-1][2]['body']
        assert body['install_id']=='a'*32 and body['profile_home']=='/fixture' and body['epoch']==7
        assert body['operation']=='session_observation' and 'profile_name' not in body
        assert body['expected_revisions']==transport.state.revisions
        return
    assert [path for _,path,_ in transport.calls] == ['/v1/coordination/runtime/latest','/v1/sessions/session/lifecycle-state']
    assert transport.calls[0][2]['body'] == dict(install_id='a'*32, profile_home='/fixture')
    body = transport.calls[1][2]['body']
    assert body.get('physical_owner') == dict(install_id='a'*32, profile_home='/fixture',epoch=7)
    assert body['operation'] == operation and 'profile_name' not in body


@pytest.mark.parametrize('operation', ['end','cwd','git_metadata'])
@pytest.mark.parametrize('stage', ['latest','lifecycle-state'])
def test_unknown_http_outcome_is_not_replayed_or_downgraded(caller, operation, stage):
    sessions, transport = caller
    if operation=='git_metadata':transport.state.sessions[0]['git_metadata_generation']=3
    if operation!='end' and stage!='latest':
        transport.failure=helpers.PATH+'session/patch'
        with pytest.raises(StoreUnavailable):invoke(sessions,operation)
        assert [path for _,path,_ in transport.calls]==['/v1/coordination/runtime/latest',helpers.PATH+'session/read',helpers.PATH+'session/patch']
        return
    transport.failure = '/v1/coordination/runtime/latest' if stage == 'latest' else '/v1/sessions/session/lifecycle-state'
    with pytest.raises(StoreUnavailable):
        invoke(sessions,operation)
    assert [path for _,path,_ in transport.calls] == (['/v1/coordination/runtime/latest'] if stage == 'latest' else
        ['/v1/coordination/runtime/latest','/v1/sessions/session/lifecycle-state'])


@pytest.mark.parametrize('operation', ['end','cwd','git_metadata'])
def test_readonly_refuses_before_any_http_or_sqlite(caller, operation):
    sessions, transport = caller
    ctx = Context(transport, sessions._ctx.scope, True, coordination_owner=sessions._ctx.coordination_owner)
    with pytest.raises(PersistenceError):
        invoke(AuroraSessions(ctx),operation)
    assert transport.calls == []


@pytest.mark.parametrize('reply', [None, {}, dict(updated=1,session=None), dict(updated=True,session={}),
    dict(updated=True,session=dict(identity=dict(id='foreign'))), dict(updated=True,session=dict(identity=[])),
    dict(updated=True,session=dict(id='session')), dict(updated=True,session=None),
    dict(updated=1,session=dict(identity=dict(id='session'))),
    dict(updated=None,session=dict(identity=dict(id='session'))),
    dict(updated='yes',session=dict(identity=dict(id='session')))])
def test_malformed_committed_ack_refuses_without_replay(caller, reply):
    sessions, transport = caller
    transport.reply = reply
    error = None
    try:
        sessions.end('session','done')
    except PersistenceError as exc:
        error = exc
    assert error is not None
    assert len(transport.calls) == 2


def test_no_epoch_is_not_authority_to_mint_or_send_a_write(caller):
    sessions,transport = caller
    transport.epoch = None
    with pytest.raises(AuthorityRefusal):
        sessions.end('session','done')
    assert [path for _,path,_ in transport.calls] == ['/v1/coordination/runtime/latest']


def test_legacy_context_retains_old_unfenced_transport_contract(caller):
    sessions,transport = caller
    legacy = AuroraSessions(Context(transport,sessions._ctx.scope,False))
    legacy.end('session','done')
    assert len(transport.calls) == 1
    assert transport.calls[0][2]['body'] == dict(operation='end',end_reason='done')
