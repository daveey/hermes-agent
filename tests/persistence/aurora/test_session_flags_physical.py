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
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora import test_transcript_replace_physical as helpers

loopback_only=helpers.loopback_only
READ=helpers.PATH+'read'
WRITE='/v1/coordination/runtime/sessions/flags/replace'


def public(conn):
    def write(sql,args,**kw):return conn.execute(sql,args).rowcount
    holder=SimpleNamespace(flush_for_read=lambda:None,_execute_write=lambda fn:fn(conn),_write_sql=write,_write_rowcount=write,
        _read_one=lambda sql,p:conn.execute(sql,p).fetchone(),_read_all=lambda sql,p:conn.execute(sql,p).fetchall())
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda:holder))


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
        def do_GET(self):
            sid=self.path.split('/')[-1].split('?')[0]
            row=next((r for r in state.sessions if r['id']==sid),None)
            self.respond(200,dict(session=row,lineage_ids=[sid]) if row else {})
        def do_PATCH(self):
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            self.respond(200,dict(updated=True))
        do_PUT=do_PATCH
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
    state.repo=AuroraSessions(state.ctx)
    def veto(*args,**kw):pytest.fail('Runtime SQLite including memory forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    monkeypatch.setattr('time.time',lambda:1700000010.)
    try:yield state
    finally:transport.close();server.shutdown();server.server_close();thread.join(5);assert not thread.is_alive()




def seed(conn,kind,flags):
    conn.execute("UPDATE sessions SET archived=?,auto_archived=?,hidden=?,pinned=0,last_read_at=3 WHERE id='root'",flags)
    if kind=='bot':conn.execute("UPDATE sessions SET title='Bot Chat',title_source='user',hidden=1 WHERE id='root'")
    if kind in ('chain','fork','inherited','fanout','cycle','tool'):
        conn.execute("UPDATE sessions SET end_reason='compression',ended_at=45 WHERE id='other'")
        conn.execute("UPDATE sessions SET parent_session_id='other',model_config=?,source=? WHERE id='root'",
            ('{"_branched_from":"other"}' if kind=='fork' else '{"_branched_from":"foreign"}' if kind=='inherited' else '{}','tool' if kind=='tool' else 'cli'))
    if kind=='fanout':
        conn.execute("INSERT INTO sessions(id,source,started_at,parent_session_id,model_config) VALUES('sibling','cli',1700000001,'other','{}')")
        conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='root'")
        conn.execute("INSERT INTO sessions(id,source,started_at,parent_session_id) VALUES('leaf','cli',1700000002,'root')")
    if kind=='cycle':conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='root'");conn.execute("UPDATE sessions SET parent_session_id='root' WHERE id='other'")


def action(repo,verb,sid='root',value=True,notify=True):
    if verb=='archive':return repo.set_archived(sid,value,notify=notify)
    if verb=='pin':return repo.set_pinned(sid,value)
    if verb=='hide':return repo.set_hidden(sid,value)
    return repo.set_read(sid,value)


@pytest.mark.parametrize('kind',['plain','bot','chain','fork','inherited','fanout','cycle','tool'])
@pytest.mark.parametrize('flags',[(0,0,0),(1,1,1),(1,0,1)])
@pytest.mark.parametrize('verb',['archive','pin','hide','read'])
@pytest.mark.parametrize('value',[False,True])
def test_public_flags_match_original_whole_transaction(cp,kind,flags,verb,value):
    with helpers.database() as conn:
        seed(conn,kind,flags);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=action(public(conn),verb,value=value);after=helpers.rows(conn)
    actual=action(cp.repo,verb,value=value)
    assert actual==expected and (cp.sessions,cp.messages)==after
    assert cp.sequence==19 and cp.workers=={k:[] for k in cp.workers}
    assert not [p for p,b in cp.requests if not p.startswith('/v1/coordination/')]


@pytest.mark.parametrize('verb',['archive','pin','hide','read'])
@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_refusal_is_not_absence_or_fallback(cp,verb,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    refused=False
    try:action(cp.repo,verb)
    except PersistenceError:refused=True
    assert refused and cp.commits==0


@pytest.mark.parametrize('reply',[(0,{}),(500,{}),(200,b'bad'),(200,{'revisions':{}}),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_commit_has_no_reread_or_replay(cp,reply):
    cp.reply=reply
    refused=False
    try:cp.repo.set_hidden('root',True)
    except PersistenceError:refused=True
    assert refused and cp.commits==1 and sum(p==READ for p,b in cp.requests)==1 and sum(p==WRITE for p,b in cp.requests)==1


def test_readonly_owner_and_conflict(cp):
    refused=False
    try:AuroraSessions(replace(cp.ctx,read_only=True)).set_hidden('root',True)
    except PersistenceError:refused=True
    assert refused and not cp.requests
    with pytest.raises(PersistenceError):
        # Call the physical entry point to prove a lost owner never acquires label authority.
        from persistence.aurora.coordination_cp.session_flags import change
        change(replace(cp.ctx,coordination_owner=None),'root','hide',True)
    assert not cp.requests
    cp.conflicts=1
    assert cp.repo.set_hidden('root',True)
    assert cp.commits==1 and sum(p==READ for p,b in cp.requests)==2


def test_archive_notification_is_suppressed_not_the_source_change(cp):
    with helpers.database() as conn:
        seed(conn,'bot',(0,0,1));cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).set_archived('root',True,notify=False);after=helpers.rows(conn)
    assert cp.repo.set_archived('root',True,notify=False)==expected
    assert (cp.sessions,cp.messages)==after and cp.commits==1


def test_missing_and_identical_rows_do_not_publish(cp):
    for verb in ('archive','pin','hide','read'):
        expected=action(cp.repo,verb,sid='missing')
        assert not (expected.changed if verb=='archive' else expected)
    assert cp.commits==0
    assert cp.repo.set_hidden('root',False)
    assert cp.commits==0


@pytest.mark.parametrize('kind',['plain','chain','fork','inherited','fanout','bot'])
@pytest.mark.parametrize('reason',['agent_close','ws_orphan_reap','superseded_by_resume','startup_orphan_reap','session_reset',None])
@pytest.mark.parametrize('archived',[False,True])
def test_recovery_clears_tip_and_whole_lineage_in_one_cut(cp,kind,reason,archived):
    with helpers.database() as conn:
        seed(conn,kind,(int(archived),1,1))
        conn.execute("UPDATE sessions SET end_reason=?,ended_at=50 WHERE id='root'",(reason,))
        cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=public(conn).unarchive_recoverable('root');after=helpers.rows(conn)
    actual=cp.repo.unarchive_recoverable('root')
    assert actual==expected and (cp.sessions,cp.messages)==after
    assert cp.commits<=1


@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_recovery_read_refusal_does_not_return_false(cp,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    refused=False
    try:cp.repo.unarchive_recoverable('root')
    except PersistenceError:refused=True
    assert refused and cp.commits==0


@pytest.mark.parametrize('marker',['_branched_from','_delegate_from','_reset_from'])
@pytest.mark.parametrize('target',['root','other'])
@pytest.mark.parametrize('verb',['archive','pin','hide','read'])
@pytest.mark.parametrize('parent',['other','inherited'])
def test_json_blob_marker_preserves_exact_parent_scoped_flag_boundary(cp,marker,target,verb,parent):
    with helpers.database() as conn:
        seed(conn,'chain',(0,0,0))
        conn.execute("UPDATE sessions SET model_config=? WHERE id='root'",(json.dumps({marker:parent}).encode(),))
        cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        expected=action(public(conn),verb,sid=target);after=helpers.rows(conn)
    actual=action(cp.repo,verb,sid=target)
    assert actual==expected and (cp.sessions,cp.messages)==after


@pytest.mark.parametrize('verb',['archive','pin','hide','read','recover'])
def test_dead_cp_public_mutation_never_touches_sqlite(cp,verb):
    transport=AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        repo=AuroraSessions(replace(cp.ctx,transport=transport))
        with pytest.raises(PersistenceError):
            if verb=='recover':repo.unarchive_recoverable('root')
            else:action(repo,verb)
        assert not cp.requests and cp.commits==0
    finally:transport.close()
