"""Public catalogue metrics use actual physical rows, never CP projection totals."""
import copy
import json
import sqlite3
import threading
from contextlib import nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite._schema_ddl import SCHEMA_SQL, DEFERRED_INDEX_SQL
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora.test_binding_original_cells import tagged

_SQLITE=sqlite3.connect
PATH='/v1/coordination/runtime/sessions/original-cells/records/hydrated/catalog/read'
VERBS=('count_with_stored_prompt','count_at_least','count_empty','is_empty_candidate',
       'first_session_started_at','longest_session_id','distinct_session_cwds','count_all','has_any_message')


def database(kind):
    conn=_SQLITE(':memory:');conn.row_factory=sqlite3.Row
    conn.executescript(SCHEMA_SQL+DEFERRED_INDEX_SQL)
    if kind=='empty':return conn
    conn.execute("INSERT INTO sessions(id,source,started_at,cwd) VALUES('z-root','cli',1700000001.,'/work'),('a-other','tool',1700000002.,'/work')")
    conn.execute("INSERT INTO sessions(id,source,started_at,ended_at,message_count,cwd) VALUES('child','cli',1700000003.,1700000005.,0,' /space ') ")
    conn.execute("UPDATE sessions SET parent_session_id='z-root' WHERE id='child'")
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp,active,compacted) VALUES('a-other','user','archived',44.,0,1),('a-other','system','hidden',45.,0,0)")
    changes={
        'hash_only':"UPDATE sessions SET system_prompt_hash='missing-body' WHERE id='z-root'",
        'empty_prompt':"UPDATE sessions SET system_prompt='' WHERE id='z-root'",
        'blob_prompt':"UPDATE sessions SET system_prompt=X'' WHERE id='z-root'",
        'null_title':"UPDATE sessions SET title=NULL WHERE id='child'",
        'empty_title':"UPDATE sessions SET title='' WHERE id='child'",
        'stale_counters':"UPDATE sessions SET message_count=999 WHERE id='z-root'",
        'stale_empty_counter':"UPDATE sessions SET message_count=999 WHERE id='child'",
        'ended_with_rows':"UPDATE sessions SET ended_at=1700000010. WHERE id='a-other'",
        'archived':"UPDATE sessions SET archived=1 WHERE id='child'",
        'nonboolean_archived':"UPDATE sessions SET archived=2 WHERE id='child'",
        'live_empty':"UPDATE sessions SET ended_at=NULL WHERE id='child'",
        'negative_count':"UPDATE sessions SET message_count=-1 WHERE id='child'",
        'blob_count':"UPDATE sessions SET message_count=X'30' WHERE id='child'",
        'hidden_messages':"UPDATE messages SET active=0,display_kind='hidden'",
        'orphan_messages':"UPDATE messages SET session_id='orphan'",
        'no_messages':"DELETE FROM messages",
        'equal_counts':"INSERT INTO messages(session_id,role,content,timestamp) VALUES('z-root','user','one',46.),('z-root','assistant','two',47.)",
        'empty_cwd':"UPDATE sessions SET cwd='  ' WHERE id='child'",
        'tab_cwd':"UPDATE sessions SET cwd=char(9) WHERE id='child'",
        'nul_cwd':"UPDATE sessions SET cwd=char(0)||'tail' WHERE id='child'",
        'blob_cwd':"UPDATE sessions SET cwd=X'2f626c6f62' WHERE id='child'",
        'negative_stamp':"UPDATE sessions SET ended_at=-9. WHERE id='child'",
        'same_start':"UPDATE sessions SET started_at=1700000000.",
        'literal_owner':"UPDATE sessions SET profile_name='different-label',model_config='{broken'",
    }
    if kind in changes:conn.execute(changes[kind])
    return conn


KINDS=('normal','empty','hash_only','empty_prompt','blob_prompt','null_title','empty_title','stale_counters',
       'archived','nonboolean_archived','live_empty','negative_count','blob_count','hidden_messages',
       'orphan_messages','no_messages','equal_counts','empty_cwd','tab_cwd','nul_cwd','blob_cwd',
       'negative_stamp','same_start','literal_owner','stale_empty_counter','ended_with_rows')


def wire(conn):
    sessions=[{key:tagged(value) for key,value in dict(row).items()}
        for row in conn.execute('SELECT rowid AS source_row_order,* FROM sessions ORDER BY rowid')]
    messages=[dict(session_id=row['session_id'],timestamp=tagged(row['timestamp']))
        for row in conn.execute('SELECT session_id,timestamp FROM messages ORDER BY id')]
    return dict(sessions=sessions,messages=messages,receipts=[],routing=[],prompts=[],prompt_revision=0)


def call(sessions,messages,verb,argument=1):
    if verb in ('count_all','has_any_message'):return getattr(messages,verb)()
    if verb=='count_at_least':return sessions.count_at_least(argument)
    if verb=='is_empty_candidate':return sessions.is_empty_candidate('child')
    if verb=='distinct_session_cwds':return sessions.distinct_session_cwds(include_archived=argument==2)
    return getattr(sessions,verb)()


def oracle(conn,verb,argument=1):
    holder=SimpleNamespace(_read_ctx=lambda:nullcontext(conn),
        _read_one=lambda sql,args=():conn.execute(sql,args).fetchone(),
        _read_all=lambda sql,args=():conn.execute(sql,args).fetchall())
    sessions=SQLiteSessionRepository(SimpleNamespace(holder=lambda:holder))
    if verb in ('count_all','has_any_message'):
        count=conn.execute('SELECT COUNT(*) FROM messages').fetchone()[0]
        return count if verb=='count_all' else count>0
    return call(sessions,None,verb,argument)


@pytest.fixture
def cp(tmp_path,monkeypatch):
    state=SimpleNamespace(requests=[],reply=None,override=None)
    with database('normal') as conn:state.value=wire(conn)
    home=tmp_path/'owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):return None
        def respond(self,status,payload):
            if status==0:self.close_connection=True;return
            data=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
            self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)))
            self.end_headers();self.wfile.write(data)
        def do_GET(self):
            # Deliberately valid but stale projected data makes base failures
            # behavioral, not collection errors or a contrived missing route.
            state.requests.append((self.path,None))
            self.respond(200,dict(sessions=[],total=0,count=0,messages=0,cwds=[]))
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state.requests.append((self.path,body))
            from tests.persistence.aurora import listing_wire
            if self.path == listing_wire.METADATA_PATH or self.path.startswith(listing_wire.PATH):
                assert {k:body[k] for k in ('install_id','profile_home')} == dict(install_id='b'*32,profile_home=str(home))
                assert self.headers['Authorization']=='Bearer fixture'
                if state.reply:
                    self.respond(*state.reply)
                else:
                    value = listing_wire.respond(self.path,body,state.value)
                    if hasattr(state,'damage'): state.damage(value)
                    self.respond(200,value)
                return
            target_path=PATH.removesuffix('catalog/read')+'read'
            expanded = PATH.removesuffix('catalog/read')+'pages/read'
            assert self.path in (PATH,target_path) or (self.path == expanded and
                state.reply == (409, {'detail': {'reason': 'storage_unavailable'}}))
            expected=dict(install_id='b'*32,profile_home=str(home))
            if self.path==target_path:
                assert isinstance(body.get('session_id'),str)
                expected['session_id']=body['session_id']
            assert body==expected
            assert self.headers['Authorization']=='Bearer fixture'
            self.respond(*(state.reply or (200,state.override if state.override is not None else state.value)))
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture'))
    state.ctx=Context(transport,ProfileScope(profile_dir=home,name='not-the-owner'),False,coordination_owner=Owner('b'*32,str(home)))
    for alias in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(alias,'http://127.0.0.1:4')
    def veto(*args,**kwargs):pytest.fail('Runtime SQLite including memory forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:yield state
    finally:
        transport.close();server.shutdown();server.server_close();thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('kind',KINDS)
def test_public_metrics_match_original_physical_operations(cp,verb,kind):
    with database(kind) as conn:
        cp.value=wire(conn);expected=oracle(conn,verb)
    result=call(AuroraSessions(cp.ctx),AuroraMessages(cp.ctx),verb)
    assert result==expected
    assert cp.requests==[(PATH,dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir)))]


@pytest.mark.parametrize('argument',[-3,0,1,2,3,4,100])
def test_count_at_least_retains_source_limit_semantics_and_readiness(cp,argument):
    with database('normal') as conn:expected=oracle(conn,'count_at_least',argument)
    assert call(AuroraSessions(cp.ctx),None,'count_at_least',argument)==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('kind',['archived','nonboolean_archived','blob_cwd','empty_cwd','tab_cwd'])
def test_cwd_all_history_includes_archives_without_normalizing_storage_class(cp,kind):
    with database(kind) as conn:cp.value=wire(conn);expected=oracle(conn,'distinct_session_cwds',2)
    assert call(AuroraSessions(cp.ctx),None,'distinct_session_cwds',2)==expected


def observe(sessions,messages,verb):
    try:return call(sessions,messages,verb)
    except PersistenceError as exc:return exc


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('status,reason',[(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_refused_or_unknown_read_is_not_retried_or_empty(cp,verb,status,reason):
    cp.reply=status,dict(detail=dict(reason=reason))
    assert isinstance(observe(AuroraSessions(cp.ctx),AuroraMessages(cp.ctx),verb),PersistenceError)
    assert len(cp.requests)==(2 if (status,reason)==(409,'storage_unavailable') else 1)
    if len(cp.requests)==2:
        assert cp.requests[1] == (PATH.removesuffix('catalog/read')+'pages/read', cp.requests[0][1])
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('verb',VERBS)
def test_read_only_handle_fresh_cut_and_empty_supported_domain(cp,verb):
    ctx=replace(cp.ctx,read_only=True)
    with database('normal') as conn:expected=oracle(conn,verb)
    assert call(AuroraSessions(ctx),AuroraMessages(ctx),verb)==expected
    with database('empty') as conn:cp.value=wire(conn);expected=oracle(conn,verb)
    assert call(AuroraSessions(ctx),AuroraMessages(ctx),verb)==expected
    assert len(cp.requests)==2


@pytest.mark.parametrize('damage',['messages_type','message_extra','message_id_type','message_timestamp_bad','unknown_session_column'])
@pytest.mark.parametrize('verb',VERBS)
def test_malformed_cut_never_returns_partial_metrics(cp,damage,verb):
    value=copy.deepcopy(cp.value)
    if damage=='messages_type':value['messages']=None
    if damage=='message_extra':value['messages'][0]['extra']=0
    if damage=='message_id_type':value['messages'][0]['session_id']=True
    if damage=='message_timestamp_bad':value['messages'][0]['timestamp']=['integer','01']
    if damage=='unknown_session_column':value['sessions'][0]['extra']=['null',None]
    cp.override=value
    assert isinstance(observe(AuroraSessions(cp.ctx),AuroraMessages(cp.ctx),verb),PersistenceError)
    assert len(cp.requests)==1


@pytest.mark.parametrize('verb',VERBS)
def test_dead_control_plane_touches_no_sqlite_path(cp,verb):
    transport=AuroraTransport(client=ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    ctx=replace(cp.ctx,transport=transport)
    try:
        with pytest.raises(PersistenceError):call(AuroraSessions(ctx),AuroraMessages(ctx),verb)
        assert cp.requests==[]
        assert not cp.ctx.scope.profile_dir.exists()
    finally:transport.close()
