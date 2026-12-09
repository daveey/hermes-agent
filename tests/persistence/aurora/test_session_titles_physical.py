"""Whole public title consumers: original SQL oracle, actual HTTP, runtime SQL veto."""
import copy
import json
import sqlite3
import threading
from contextlib import contextmanager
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
from persistence.conversation.sessions import TitleSource
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store import titles
from persistence.conversation.session_records import session_record
from tests.persistence.aurora import test_session_records_physical as original
from tests.persistence.aurora.test_session_hydration_physical import prompt

_SQLITE = original._SQLITE
ROOT = '/v1/coordination/runtime/sessions/original-cells/records'
CATALOG = ROOT+'/hydrated/catalog/read'
TITLE_CATALOG = ROOT+'/hydrated/title-catalog/read'


@pytest.fixture
def cp(tmp_path,monkeypatch):
    for key in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(key,'http://127.0.0.1:4')
    state=SimpleNamespace(rows=[],prompts=[],messages=[],requests=[],reply=None,override=None,excluded=[])
    home=tmp_path/'owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            return None
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path,body))
            assert self.headers['Authorization']=='Bearer fixture-token'
            assert body['install_id']=='b'*32 and body['profile_home']==str(home)
            expanded = self.path in (ROOT+'/pages/read', ROOT+'/hydrated/pages/read')
            assert self.path in (CATALOG,TITLE_CATALOG,ROOT+'/read',ROOT+'/hydrated/read') or (
                expanded and state.reply == (409, {'detail': {'reason': 'storage_unavailable'}}))
            owner_only = self.path in (CATALOG,TITLE_CATALOG) or (expanded and 'session_id' not in body)
            assert body.keys()==({'install_id','profile_home'} if owner_only else {'install_id','profile_home','session_id'})
            value=original.wire(state.rows)
            value['messages']=state.messages
            if '/hydrated/' in self.path:
                value.update(prompts=state.prompts,prompt_revision=0)
            status,value=state.reply or (200,state.override if state.override is not None else value)
            if status == 200 and self.path == TITLE_CATALOG:
                value.setdefault('excluded_typed_legacy', state.excluded)
            if status==0:
                self.close_connection=True
                return
            raw=json.dumps(value).encode()
            self.send_response(status)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01})
    thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture-token'))
    state.ctx=Context(transport,ProfileScope(profile_dir=home,name='not-owner'),False,coordination_owner=Owner('b'*32,str(home)))
    def veto(*args,**kwargs):
        pytest.fail('Runtime SQLite connect including memory prohibited')
    monkeypatch.setattr(sqlite3,'connect',veto)
    monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:
        yield state
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


class Holder:
    def __init__(self,conn):
        self.conn=conn
    def flush_for_read(self):
        # Oracle writes are synchronous; no queued token deltas exist.
        return None
    def _read_one(self,sql,args=()):
        return self.conn.execute(sql,args).fetchone()
    def _read_all(self,sql,args=()):
        return self.conn.execute(sql,args).fetchall()
    def _read_retrying_ioerr(self,callback):
        return callback(self.conn)
    @contextmanager
    def _read_ctx(self):
        yield self.conn


@contextmanager
def oracle(cp,rows,bodies=(),messages=()):
    with _SQLITE(':memory:') as conn:
        conn.row_factory=sqlite3.Row
        text={'id','title','title_source','system_prompt','system_prompt_hash','tool_names','source','created_source',
              'parent_session_id','session_key','model_config'}
        real={'started_at','ended_at','last_activity_at'}
        ddl=','.join('"'+key+'"'+(' TEXT PRIMARY KEY' if key=='id' else ' TEXT' if key in text else ' REAL' if key in real else '') for key in original.COLUMNS)
        conn.execute('CREATE TABLE sessions('+ddl+')')
        conn.execute('CREATE INDEX idx_sessions_started ON sessions(started_at DESC)')
        conn.execute('CREATE UNIQUE INDEX idx_sessions_title_unique ON sessions(title) WHERE title IS NOT NULL')
        conn.execute('CREATE TABLE system_prompts(hash TEXT PRIMARY KEY,prompt TEXT)')
        conn.execute('CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,timestamp REAL)')
        conn.execute('CREATE INDEX idx_messages_session ON messages(session_id,id)')
        for row in rows:
            conn.execute('INSERT INTO sessions(rowid,'+','.join(original.COLUMNS)+') VALUES('+','.join('?' for _ in range(len(original.COLUMNS)+1))+')',
                         (row['source_row_order'],*(row[key] for key in original.COLUMNS)))
        conn.executemany('INSERT INTO system_prompts VALUES(?,?)',bodies)
        conn.executemany('INSERT INTO messages(session_id,timestamp) VALUES(?,?)',messages)
        from tests.persistence.aurora.test_binding_original_cells import tagged
        cp.messages=[dict(session_id=row['session_id'],timestamp=tagged(row['timestamp'])) for row in conn.execute('SELECT * FROM messages')]
        cp.rows=[dict(row) for row in conn.execute('SELECT rowid AS source_row_order,* FROM sessions ORDER BY rowid')]
        cp.prompts=[prompt(row['rowid'],row['hash'],row['prompt']) for row in conn.execute('SELECT rowid,* FROM system_prompts')]
        yield Holder(conn)


def expected(holder,method,arg,excluding='self'):
    if method=='get_by_title':
        row=titles.get_session_by_title(holder,arg)
        return session_record(row) if row else None
    if method=='get_title_source':
        raw=titles.get_session_title_source(holder,arg)
        return {item.value:item for item in TitleSource}.get(raw)
    if method=='title_holder':
        row=holder._read_one('SELECT id FROM sessions WHERE title=? AND id!=?',(arg,excluding)) if arg else None
        return row[0] if row else None
    functions={'get_title':titles.get_session_title,'resolve_by_title':titles.resolve_session_by_title,
               'next_title_in_lineage':titles.get_next_title_in_lineage}
    return functions[method](holder,arg)


def observed(repo,method,arg,excluding='self'):
    try:
        return getattr(repo,method)(arg,**({'excluding':excluding} if method=='title_holder' else {}))
    except (PersistenceError, ValueError) as exc:
        return exc


@pytest.mark.parametrize('method',['get_title','get_title_source'])
@pytest.mark.parametrize('title,source',[(None,'user'),('','user'),('raw\x00雪','llm'),(b'blob','derived'),('stored','unknown')])
def test_scalar_titles_do_not_hydrate_or_degrade_unrelated_cells(cp,method,title,source):
    rows=[original.row('sid',title=title,title_source=source,started_at='broken',runtime_revision='broken',
                       model_config=b'bad',tool_names=b'bad',system_prompt_hash='unused')]
    with oracle(cp,rows) as holder:
        want=expected(holder,method,'sid')
    assert observed(AuroraSessions(cp.ctx),method,'sid')==want
    assert cp.requests==[(ROOT+'/read',dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir),session_id='sid'))]


@pytest.mark.parametrize('method',['get_by_title','resolve_by_title','next_title_in_lineage','title_holder'])
@pytest.mark.parametrize('query',['Topic','topic','TOPIC','雪','%_\\','nul\x00suffix','','missing','Topic #99'])
def test_title_catalog_exact_like_numbering_and_nul_match_original(cp,method,query):
    values=['Topic','Topic #100','topic #2','Topic #garbage','Topic #','雪 #%','%_\\ #9','nul\x00title','nul #7','']
    rows=[original.row('s'+str(i),i-6,title=title,started_at=1700000000.+i) for i,title in enumerate(values)]
    with oracle(cp,rows) as holder:
        want=expected(holder,method,query)
    assert observed(AuroraSessions(cp.ctx),method,query)==want
    if query or method!='title_holder':
        assert cp.requests==[(TITLE_CATALOG if method=='get_by_title' else CATALOG,
                             dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir)))]
    else:
        assert cp.requests==[]


@pytest.mark.parametrize('titles_in_db,query',[
    (['Topic #garbage'],'Topic'),(['Topic #0'],'Topic'),(['Topic #0003'],'Topic'),
    (['Topic #٣'],'Topic'),(['Topic #4\n'],'Topic'),(['Topic #8\nextra'],'Topic'),
    (['Case #2','case #7'],'CASE'),(['    '],'    '),([' #5'],''),([], 'Topic #99'),
    (['a\nb #3'],'a\nb'),(['Topic\x00 #9'],'Topic\x00')])
def test_next_title_uses_original_regex_after_sql_like_without_sanitization(cp,titles_in_db,query):
    with oracle(cp,[original.row(str(i),i,title=title) for i,title in enumerate(titles_in_db)]) as holder:
        want=expected(holder,'next_title_in_lineage',query)
    assert observed(AuroraSessions(cp.ctx),'next_title_in_lineage',query)==want


@pytest.mark.parametrize('starts',[(1.,2.),(2.,1.),(3.,3.),(None,-1.),('not-epoch',1700000000.),(b'epoch','text')])
def test_resolve_prefers_latest_raw_epoch_not_number_or_projected_id(cp,starts):
    rows=[original.row('z-first',-2,title='Topic #100',started_at=starts[0]),
          original.row('a-second',9,title='Topic #2',started_at=starts[1])]
    with oracle(cp,rows) as holder:
        want=expected(holder,'resolve_by_title','Topic')
    cp.rows.reverse()
    assert observed(AuroraSessions(cp.ctx),'resolve_by_title','Topic')==want
    assert len(cp.requests)==1


@pytest.mark.parametrize('archived,auto,reason',[(0,0,None),(1,0,None),(1,1,None),(1,0,'agent_close'),
    (1,0,'ws_orphan_reap'),(1,0,'superseded_by_resume'),(1,0,'startup_orphan_reap'),(1,0,'user_close'),('0','0','user_close')])
@pytest.mark.parametrize('method',['get_by_title','resolve_by_title','title_holder'])
def test_bot_retirement_uses_holder_flags_and_samecut_preferred_tip(cp,archived,auto,reason,method):
    rows=[original.row('root',1,title='Bot Chat',archived=archived,auto_archived=auto,end_reason='compression'),
          original.row('child',2,parent_session_id='root',started_at=1700000001.,end_reason=reason,ended_at=1700000002.),
          original.row('numbered',3,title='Bot Chat #99',started_at=1700000003.)]
    with oracle(cp,rows) as holder:
        want=expected(holder,method,'Bot Chat')
    assert observed(AuroraSessions(cp.ctx),method,'Bot Chat')==want
    assert len(cp.requests)==1


@pytest.mark.parametrize('active',['a','b'])
def test_bot_tip_observes_original_message_activity_in_same_snapshot(cp,active):
    rows=[original.row('root',1,title='Bot Chat',archived=1,end_reason='compression'),
          original.row('a',2,parent_session_id='root',started_at=1700000001.,ended_at=1700000004.,end_reason='user_close'),
          original.row('b',3,parent_session_id='root',started_at=1700000002.,ended_at=1700000004.,end_reason='agent_close')]
    with oracle(cp,rows,messages=[(active,1700000009.)]) as holder:
        want=expected(holder,'get_by_title','Bot Chat')
    assert observed(AuroraSessions(cp.ctx),'get_by_title','Bot Chat')==want
    assert len(cp.requests)==1


@pytest.mark.parametrize('change',[dict(source=b'cli'),dict(created_source=b'subagent'),dict(model_config=b'{}')])
def test_bot_tip_allows_actual_blob_storage_classes_without_text_fabrication(cp,change):
    rows=[original.row('root',1,title='Bot Chat',archived=1,end_reason='compression'),
          original.row('child',2,parent_session_id='root',end_reason='agent_close') | change]
    with oracle(cp,rows) as holder:
        want=expected(holder,'get_by_title','Bot Chat')
    assert observed(AuroraSessions(cp.ctx),'get_by_title','Bot Chat')==want


@pytest.mark.parametrize('body',[None,'','original\x00雪',b'blob'])
def test_title_lookup_resolves_prompt_only_not_tool_hash(cp,body):
    rows=[original.row('sid',title='Topic',system_prompt_hash='prompt',system_prompt='inline',tool_names='a'*64)]
    with oracle(cp,rows,[('prompt',body),('a'*64,'["tool"]')]) as holder:
        want=expected(holder,'get_by_title','Topic')
    assert observed(AuroraSessions(cp.ctx),'get_by_title','Topic')==want
    assert want.tool_names=='a'*64 and want.tool_pin is None


@pytest.mark.parametrize('excluding',['sid','different',None])
def test_title_holder_excludes_sql_null_and_self_without_bot_retirement(cp,excluding):
    with oracle(cp,[original.row('sid',title='Bot Chat',archived=1,end_reason='user_close')]) as holder:
        want=expected(holder,'title_holder','Bot Chat',excluding)
    assert observed(AuroraSessions(cp.ctx),'title_holder','Bot Chat',excluding)==want


@pytest.mark.parametrize('method',['get_title','get_title_source','get_by_title','resolve_by_title','next_title_in_lineage','title_holder'])
@pytest.mark.parametrize('status,reason',[(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_all_title_read_refusals_fail_closed_without_replay_or_sqlite(cp,method,status,reason):
    cp.reply=(status,dict(detail=dict(reason=reason)))
    assert isinstance(observed(AuroraSessions(cp.ctx),method,'sid'),PersistenceError)
    expands = (status,reason)==(409,'storage_unavailable') and method!='get_by_title'
    assert len(cp.requests)==(2 if expands else 1)
    if expands:
        assert cp.requests[1][0].endswith('/pages/read')
        assert cp.requests[1][1] == cp.requests[0][1]


@pytest.mark.parametrize('damage',['missing_prompts','bad_revision','duplicate_order','bad_scalar','no_records'])
def test_catalog_malformed_cut_never_uses_legacy_listing(cp,damage):
    cp.rows=[original.row('sid',title='Topic')]
    value=original.wire(cp.rows)|dict(prompts=[],prompt_revision=0)
    changes={'missing_prompts':lambda: value.pop('prompts'),'bad_revision':lambda: value.update(prompt_revision=True),
             'duplicate_order':lambda: value['sessions'].append(copy.deepcopy(value['sessions'][0])),
             'bad_scalar':lambda: value['sessions'][0].update(title=['integer','01']),
             'no_records':lambda: value.update(sessions=None)}
    changes[damage]()
    cp.override=value
    assert isinstance(observed(AuroraSessions(cp.ctx),'get_by_title','Topic'),PersistenceError)
    assert len(cp.requests)==1


@pytest.mark.parametrize('message',[None,{},dict(session_id=None,timestamp=['null',None]),
    dict(session_id='root',timestamp=['real','0x1p+999999']),dict(session_id='root',timestamp=['null',None],extra=0)])
def test_bot_tip_rejects_malformed_samecut_messages_with_typed_error(cp,message):
    cp.rows=[original.row('root',title='Bot Chat',archived=1,end_reason='compression')]
    cp.override=original.wire(cp.rows)|dict(prompts=[],prompt_revision=0)
    cp.override['messages']=[message]
    assert isinstance(observed(AuroraSessions(cp.ctx),'get_by_title','Bot Chat'),PersistenceError)
    assert len(cp.requests)==1


def test_catalog_readonly_fresh_and_empty_owner_are_supported(cp):
    repo=AuroraSessions(replace(cp.ctx,read_only=True))
    assert observed(repo,'get_by_title','Topic') is None
    cp.rows=[original.row('sid',title='Topic')]
    actual=observed(repo,'get_by_title','Topic')
    assert not isinstance(actual,(PersistenceError,ValueError)) and actual is not None
    assert actual.session_id=='sid'
    cp.rows[0]['title']='Changed'
    assert observed(repo,'get_by_title','Topic') is None
    assert len(cp.requests)==3

@pytest.mark.parametrize('stored,query', [
    (b'Topic #2', 'Topic'), (b'tOpIc #2', 'TOPIC'), (b'Topic #2\x00ignored', 'Topic'),
    (b'%_\\ #2', '%_\\'), ('雪 #2'.encode(), '雪'), (b'\xff #2', '\ufffd'),
    (b'nul\x00 #2', 'nul\x00'), (b'Other #2', 'Topic'), (None, 'Topic')])
def test_blob_numbered_title_resolution_matches_original_like_without_rewriting(cp, stored, query):
    rows = [original.row('sid', title=stored)]
    with oracle(cp, rows) as holder:
        want = expected(holder, 'resolve_by_title', query)
    before = copy.deepcopy(cp.rows)
    assert observed(AuroraSessions(cp.ctx), 'resolve_by_title', query) == want
    assert cp.rows == before
    assert len(cp.requests) == 1


def test_title_lookup_empty_with_explicit_typed_exclusions_never_hydrates(cp):
    cp.excluded = ['typed']
    assert AuroraSessions(cp.ctx).get_by_title('Bot Chat') is None
    assert [path for path, _ in cp.requests] == [TITLE_CATALOG]


@pytest.mark.parametrize('excluded', [None, ['sid'], ['typed', 'typed'], [True], ['']])
def test_title_lookup_refuses_malformed_or_overlapping_exclusions(cp, excluded):
    cp.rows = [original.row('sid', title='Topic')]
    cp.excluded = excluded
    assert isinstance(observed(AuroraSessions(cp.ctx), 'get_by_title', 'Topic'), PersistenceError)
    assert len(cp.requests) == 1


def test_partial_title_catalog_never_proves_bot_retirement(cp):
    cp.rows = [original.row('root', title='Bot Chat', archived=1, end_reason='user_close')]
    cp.excluded = ['typed-tip']
    assert isinstance(observed(AuroraSessions(cp.ctx), 'get_by_title', 'Bot Chat'), PersistenceError)
    assert len(cp.requests) == 1
