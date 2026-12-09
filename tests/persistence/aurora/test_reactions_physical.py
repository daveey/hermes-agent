"""Original public reaction transactions, complete source rows, owned HTTP only."""
import copy
import json
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tests.persistence.aurora.conditional_peer import missing_conditional

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.messages import SQLiteMessageRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

loopback_only=helpers.loopback_only
READ=helpers.PATH+'read'
WRITE='/v1/coordination/runtime/transcript/reactions/replace'


def tagged(tables):
    return [[{k:helpers.old.tagged(v) for k,v in row.items()} for row in rows] for rows in tables]


def seed(conn,meta,*,parent=False,removed=False,fork=False):
    if parent:
        conn.execute("UPDATE sessions SET end_reason='compression',ended_at=50 WHERE id='other'")
        conn.execute("UPDATE sessions SET parent_session_id='other',created_source=? WHERE id='root'",('branch' if fork else None,))
        conn.execute("UPDATE messages SET session_id='other' WHERE id=1")
    conn.execute('UPDATE messages SET display_metadata=?,active=?,compacted=? WHERE id=1',(meta,0 if removed else 1,0))


def public(conn):
    holder=SimpleNamespace(flush_for_read=lambda:None,_execute_write=lambda fn:fn(conn),_read_one=lambda sql,p:conn.execute(sql,p).fetchone(),
        _read_all=lambda sql,p:conn.execute(sql,p).fetchall())
    return SQLiteMessageRepository(SimpleNamespace(holder=lambda:holder))


@pytest.fixture
def cp(tmp_path,monkeypatch):
    with helpers.database() as conn:sessions,messages=helpers.rows(conn)
    state=SimpleNamespace(sessions=sessions,messages=messages,sequence=19,
        workers={k:[] for k in ('executions','receipts','turn_leases','compression_locks','handoffs')},native_lease=None,
        revisions=dict(metadata=2,authority=3,ledger=4,workers=5),requests=[],commits=0,reply=None,conflicts=0,read_reply=None)
    home=tmp_path/'owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):return None
        def respond(self,status,payload):
            if status==0:self.close_connection=True;return
            data=payload if type(payload) is bytes else json.dumps(payload).encode()
            self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)))
            self.end_headers();self.wfile.write(data)
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path,body))
            if self.path.startswith('/v1/coordination/'):
                assert body['install_id']=='a'*32 and body['profile_home']==str(home)
                assert self.headers['Authorization']=='Bearer fixture'
            if self.path.endswith('/runtime/latest'):
                self.respond(200,dict(epoch=7,revision=state.revisions['authority'],instance_id='fixture'));return
            if self.path==READ:
                value=helpers.wire(state)
                self.respond(*(state.read_reply or (200,dict(source=value,revisions=copy.deepcopy(state.revisions),cut=helpers.old.digest(value)))));return
            if self.path==WRITE:
                if state.conflicts:
                    state.conflicts-=1;state.revisions['authority']+=1
                    self.respond(409,dict(detail=dict(reason='revision_conflict')));return
                from persistence.aurora.coordination_cp.original_cells import scalar
                state.sessions[:]=[{k:scalar(v) for k,v in r.items()} for r in body['sessions']]
                state.messages[:]=[{k:scalar(v) for k,v in r.items()} for r in body['messages']]
                state.revisions['authority']+=1;state.commits+=1
                self.respond(*(state.reply or (200,dict(revisions=copy.deepcopy(state.revisions)))));return
            # Baseline projected reaction ACK is successful, but does not mutate originals.
            self.respond(200,dict(found=True,reactions=[]))
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture'))
    state.ctx=Context(transport,ProfileScope(profile_dir=home,name='not-owner'),False,coordination_owner=Owner('a'*32,str(home)))
    state.repo=AuroraMessages(state.ctx)
    def veto(*args,**kw):pytest.fail('Runtime SQLite including memory forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    monkeypatch.setattr('time.time',lambda:1700000010.)
    try:yield state
    finally:transport.close();server.shutdown();server.server_close();thread.join(5);assert not thread.is_alive()


METADATA=[None,'{}','bad','{"reactions":[{"emoji":"x","author":"user","at":4}]}','{"extra":2,"reactions":[{"emoji":"x","author":"user","at":4,"seen":true},7,{"emoji":"z","author":"bot"}]}',
    '{"reactions":[{"emoji":"x","author":"user","at":4}],"reactions":null}',
    '{"reactions":null,"reactions":[{"emoji":"x","author":"user","at":4}]}',
    '"{\\"reactions\\":[{\\"emoji\\":\\"x\\",\\"author\\":\\"user\\",\\"at\\":4}]}"',
    '{"reactions":[{"emoji":"x","author":"user","at":4}]}\x00tail',
    b'{"reactions":[{"emoji":"x","author":"user","at":4}]}']


@pytest.mark.parametrize('meta',METADATA)
@pytest.mark.parametrize('emoji',[None,'x','new','\ud800'])
@pytest.mark.parametrize('parent,removed,fork',[(False,False,False),(True,False,False),(True,True,False),(True,False,True)])
def test_set_reaction_matches_whole_public_original_transaction(cp,meta,emoji,parent,removed,fork):
    with helpers.database() as conn:
        seed(conn,meta,parent=parent,removed=removed,fork=fork);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).set_reaction('root',1,emoji,author='user');after=helpers.rows(conn)
    actual=cp.repo.set_reaction('root',1,emoji,author='user')
    assert actual==expected and (cp.sessions,cp.messages)==after
    # Python equality erases INTEGER/REAL distinctions at the signed boundary.
    assert tagged((cp.sessions,cp.messages))==tagged(after)
    assert cp.sequence==19 and cp.workers=={k:[] for k in cp.workers}


@pytest.mark.parametrize('meta',METADATA)
@pytest.mark.parametrize('parent,removed,fork',[(False,False,False),(True,False,False),(True,True,False),(True,False,True)])
def test_take_unseen_matches_original_selection_and_atomic_ack(cp,meta,parent,removed,fork):
    with helpers.database() as conn:
        seed(conn,meta,parent=parent,removed=removed,fork=fork);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).take_unseen_reactions('root');after=helpers.rows(conn)
    actual=cp.repo.take_unseen_reactions('root')
    assert actual==expected and (cp.sessions,cp.messages)==after
    # Python equality erases INTEGER/REAL distinctions at the signed boundary.
    assert tagged((cp.sessions,cp.messages))==tagged(after)
    assert cp.repo.take_unseen_reactions('root')==()


@pytest.mark.parametrize('verb',['set','take'])
@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_refusals_never_fallback_or_become_absence(cp,verb,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    refused=False
    try:
        if verb=='set':cp.repo.set_reaction('root',1,'new',author='user')
        else:cp.repo.take_unseen_reactions('root')
    except PersistenceError:refused=True
    assert refused and cp.commits==0


@pytest.mark.parametrize('reply',[(0,{}),(500,{}),(200,b'bad'),(200,{'revisions':{}})])
def test_unknown_commit_never_rereads_or_replays(cp,reply):
    cp.reply=reply
    with pytest.raises(PersistenceError):cp.repo.set_reaction('root',1,'new',author='user')
    assert cp.commits==1 and sum(p==READ for p,b in cp.requests)==1 and sum(p==WRITE for p,b in cp.requests)==1


def test_readonly_owner_and_conflict(cp):
    refused=False
    try:AuroraMessages(replace(cp.ctx,read_only=True)).set_reaction('root',1,'x',author='user')
    except PersistenceError:refused=True
    assert refused and not cp.requests
    cp.conflicts=1
    assert cp.repo.set_reaction('root',1,'x',author='user')
    assert cp.commits==1 and sum(p==READ for p,b in cp.requests)==2


def test_seen_ack_changes_parent_and_tip_in_one_commit(cp):
    meta=json.dumps(dict(reactions=[dict(emoji='x',author='user',at=4),dict(emoji='b',author='bot',at=5)]))
    with helpers.database() as conn:
        seed(conn,meta,parent=True)
        conn.execute('UPDATE messages SET display_metadata=? WHERE id IN (2,3)',(meta,))
        cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).take_unseen_reactions('root');after=helpers.rows(conn)
    assert len(expected)==3
    assert cp.repo.take_unseen_reactions('root')==expected
    assert (cp.sessions,cp.messages)==after and cp.commits==1
    assert cp.requests[-1][1]['touched']==[1,2,3]
    assert cp.repo.take_unseen_reactions('root')==() and cp.commits==1


@pytest.mark.parametrize('counter',[
    '0'*5000+'7suffix','9'*5000+'suffix',
    '-9223372036854775809tail',float(-(2**63)),
    b'\n-1060777414939371569188.68203\x00',
    b'3088179091014777041\x00', '3088179091014777041\x00',
    '3088179091014777041suffix',b'+0003088179091014777041\x00',
    -(2**63), '-9223372036854775808tail',
    '+0e2suffix',b'0\x00', b'0e2\x00',
])
@pytest.mark.parametrize('verb',['set','take'])
def test_large_original_counter_is_not_an_unrelated_refusal(cp,counter,verb):
    meta='{"reactions":[{"emoji":"x","author":"user","at":4}]}'
    with helpers.database() as conn:
        seed(conn,meta)
        conn.execute("UPDATE sessions SET transcript_revision=? WHERE id='root'",(counter,))
        cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).set_reaction('root',1,'new',author='user') if verb=='set' else public(conn).take_unseen_reactions('root')
        after=helpers.rows(conn)
    try:actual=cp.repo.set_reaction('root',1,'new',author='user') if verb=='set' else cp.repo.take_unseen_reactions('root')
    except (ValueError,PersistenceError) as exc:actual=('unexpected refusal',type(exc).__name__)
    assert actual==expected and (cp.sessions,cp.messages)==after
    # Python equality erases INTEGER/REAL distinctions at the signed boundary.
    assert tagged((cp.sessions,cp.messages))==tagged(after)


@pytest.mark.parametrize('value',[2**63-1,-(2**63),float(-(2**63))])
@pytest.mark.parametrize('amount',[-1025,-1,0,1,1025])
def test_counter_arithmetic_storage_class_and_operand_overflow(cp,value,amount):
    from persistence.aurora.coordination_cp.transcript_rows import increment
    with helpers._SQLITE(':memory:') as conn:
        conn.execute('CREATE TABLE counters(n INTEGER)')
        conn.execute('INSERT INTO counters VALUES(?)',(value,))
        prior=conn.execute('SELECT n FROM counters').fetchone()[0]
        conn.execute('UPDATE counters SET n=n+?',(amount,))
        expected=conn.execute('SELECT n FROM counters').fetchone()[0]
    assert helpers.old.tagged(increment(prior,amount))==helpers.old.tagged(expected)
    assert not cp.requests
