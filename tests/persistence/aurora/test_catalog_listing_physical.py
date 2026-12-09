"""Whole original public listing and summary oracle, runtime SQL forbidden."""
import copy
import json
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from session_rules.turns import SUMMARY_PREFIX, _SUMMARY_END_MARKER, _MERGED_SUMMARY_DELIMITER, _MERGED_PRIOR_CONTEXT_HEADER
from persistence.aurora._sessions import AuroraSessions
import hashlib


def _digest(source):
    return hashlib.sha256(json.dumps(source,ensure_ascii=False,sort_keys=True,separators=(',', ':'),allow_nan=False).encode('utf-8')).hexdigest()
from persistence.aurora.coordination_cp.transcript import COLUMNS
from persistence.conversation.sessions import SessionQuery, SessionWindow, SessionOrder
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_catalog_selectors_physical as helpers
from tests.persistence.aurora import test_catalog_metrics_physical as transport
from tests.persistence.aurora.test_binding_original_cells import tagged

loopback_only=helpers.loopback_only
PATH='/v1/coordination/runtime/sessions/original-cells/catalog/read'


def wire(conn):
    original=helpers.wire(conn)
    original['receipts']=[dict(row) for row in conn.execute('SELECT key,value FROM state_meta')]
    source=dict(transcript=dict(original=original,
        messages=[{k:tagged(row[k]) for k in COLUMNS} for row in conn.execute('SELECT * FROM messages ORDER BY id')],
        sequence=conn.execute('SELECT COALESCE(MAX(id),0) FROM messages').fetchone()[0]),
        ledger=dict(delegations=[],subagents=[]),topics=dict(modes=[],bindings=[]),topics_revision=0)
    return dict(revisions=dict(metadata=0,authority=0,ledger=0,workers=0),source=source,cut=_digest(source))


def database(kind):
    conn=helpers.database('normal')
    conn.execute("UPDATE sessions SET message_count=4,last_read_at=1700000000.,system_prompt_hash='body'")
    changes={
        'hidden':"UPDATE sessions SET hidden=1 WHERE id='new'",
        'archived':"UPDATE sessions SET archived=1 WHERE id='new'",
        'pin':"UPDATE sessions SET pinned=1,archived=1 WHERE id='new'",
        'cwd':"UPDATE sessions SET cwd='/work/a',git_repo_root='/work' WHERE id='new'",
        'local':"UPDATE sessions SET source='local',created_source='web' WHERE id='new'",
        'title':"UPDATE sessions SET title='AN-94' WHERE id='new'",
        'compression':"UPDATE sessions SET parent_session_id='old' WHERE id='new'",
        'prompt':"UPDATE sessions SET tool_names='body',system_prompt='stale'",
        'preview':"UPDATE messages SET content='  hello'||char(10)||'world',active=0,display_kind='normal'",
        'hidden_preview':"UPDATE messages SET display_kind='hidden'",
        'no_activity':"UPDATE sessions SET last_activity_at=NULL,started_at=-9",
    }
    if kind in changes:conn.execute(changes[kind])
    if kind=='compression':conn.execute("UPDATE sessions SET end_reason='compression',ended_at=1700000005. WHERE id='old'")
    if kind=='reset':
        conn.execute("UPDATE sessions SET end_reason='session_reset',ended_at=1700000005. WHERE id='old'")
        conn.execute("UPDATE sessions SET parent_session_id='old',model_config='{\"_reset_from\":\"old\"}' WHERE id='new'")
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:old',json.dumps(dict(session_id='old',lineage=['old','new']))))
    return conn


@pytest.fixture
def cp(tmp_path,monkeypatch):
    state=SimpleNamespace(requests=[],reply=None)
    # Warm the original schema parser before the runtime SQL veto. Its compact
    # column cache is part of the oracle, not an Aurora evaluator.
    from tests._fixtures.persistence_sqlite.conversation._store.portability import _compact_session_cols
    _compact_session_cols(tmp_path)
    home=tmp_path/'absent-owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def respond(self,status,value):
            if status==0:self.close_connection=True;return
            data=json.dumps(value).encode();self.send_response(status)
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state.requests.append((self.path,body))
            from tests.persistence.aurora import listing_wire
            bounded = self.path.startswith(listing_wire.PATH) or self.path == listing_wire.METADATA_PATH
            assert bounded or self.path in getattr(state, 'paths', {PATH}) or hasattr(state, 'respond')
            assert {k: body[k] for k in ('install_id', 'profile_home')} == dict(install_id='b'*32,profile_home=str(home))
            assert self.headers['Authorization']=='Bearer fixture'
            if state.reply:
                self.respond(*state.reply)
                return
            if hasattr(state, 'respond'):
                self.respond(200, state.respond(self.path, body))
                return
            value = state.value
            if bounded:
                value = listing_wire.respond(self.path, body, value['source']['transcript']['original'],
                                             value['source']['transcript']['messages'])
                if hasattr(state, 'damage'):
                    state.damage(value)
                self.respond(200, value)
                return
            if self.path != PATH and 'admissions' in value.get('source', {}):
                value = copy.deepcopy(value)
                value['source'].pop('admissions')
                value['cut'] = _digest(value['source'])
            self.respond(*(state.reply or (200,value)))
        def do_GET(self):
            state.requests.append((self.path,None))
            self.respond(200,dict(sessions=[],total=0))
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    client=transport.AuroraTransport(client=transport.ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture'))
    state.ctx=transport.Context(client,transport.ProfileScope(profile_dir=home,name='foreign-label'),False,
        coordination_owner=transport.Owner('b'*32,str(home)))
    for alias in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(alias,'http://127.0.0.1:4')
    def veto(*args,**kwargs):pytest.fail('Runtime SQLite including memory forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:yield state
    finally:client.close();server.shutdown();server.server_close();thread.join(timeout=5)


KINDS=('normal','hidden','archived','pin','cwd','local','title','compression','prompt','preview','hidden_preview','no_activity','reset')
QUERIES=(SessionQuery(),SessionQuery(order=SessionOrder.LAST_ACTIVE),SessionQuery(include_pinned=True),
    SessionQuery(include_children=True,include_archived=True,include_hidden=True),SessionQuery(archived_only=True),
    SessionQuery(sources=('local',),local_created_sources=('web',)),SessionQuery(workspace_key='/work'),
    SessionQuery(order=SessionOrder.LAST_ACTIVE,search_text='an94'),SessionQuery(order=SessionOrder.LAST_ACTIVE,id_query='new'),
    SessionQuery(min_message_count=3),SessionQuery(project_compression_tips=False))


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('query',QUERIES)
@pytest.mark.parametrize('compact',[False,True])
def test_whole_public_list_matches_sqlite(cp,kind,query,compact):
    with database(kind) as conn:
        cp.value=wire(conn);repo=helpers.original(conn)
        repo._store.holder().flush_token_counts=lambda:None
        # original() returns a fresh holder only once; retain it for batching.
        holder=repo._store.holder();holder.flush_token_counts=lambda:None
        repo._store.holder=lambda:holder
        expected=repo.list_sessions(query,SessionWindow(limit=1),compact_rows=compact)
    assert AuroraSessions(cp.ctx).list_sessions(query,SessionWindow(limit=1),compact_rows=compact)==expected
    from tests.persistence.aurora.listing_wire import PATH as bounded_path, METADATA_PATH
    assert all(path.startswith(bounded_path) or path == METADATA_PATH for path, _ in cp.requests)
    selected = {str(sid) for row in expected for sid in (row.session.session_id, *row.lineage_ids)}
    assert all(body.get('session_id') in selected for path, body in cp.requests if path.endswith(('/record/read', '/messages/page')))


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('sid',['old','new','absent'])
@pytest.mark.parametrize('compact',[False,True])
def test_whole_public_summary_matches_sqlite(cp,kind,sid,compact):
    with database(kind) as conn:
        cp.value=wire(conn);repo=helpers.original(conn)
        holder=repo._store.holder();holder.flush_token_counts=lambda:None;repo._store.holder=lambda:holder
        expected=repo.summary(sid,compact_rows=compact)
    assert AuroraSessions(cp.ctx).summary(sid,compact_rows=compact)==expected
    assert len(cp.requests) == (3 if expected is not None else 1)


@pytest.mark.parametrize('verb',['list','summary'])
@pytest.mark.parametrize('damage',['version','metadata','activity','timestamp'])
def test_corruption_fails_closed(cp,verb,damage):
    with database('normal') as conn:cp.value=wire(conn)
    def corrupt(value):
        if damage == 'version': value['version'] = 3
        if damage == 'metadata': value['sessions'][0]['session']['id'] = ['integer', '01']
        if damage == 'activity': value['sessions'][0]['activity']['has_messages'] = 'yes'
        if damage == 'timestamp': value['sessions'][0]['activity']['trusted_message_at'] = ['real', 'nan']
    cp.damage = corrupt
    refused=False
    try:
        repo=AuroraSessions(cp.ctx)
        repo.list_sessions(SessionQuery()) if verb=='list' else repo.summary('old')
    except PersistenceError:
        refused=True
    assert refused, 'Corrupt cut must produce a typed refusal, not a plausible record'
    assert len(cp.requests)==1 and not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('status',[0,409,500])
def test_unknown_is_not_empty_retried_or_fallback(cp,status):
    cp.reply=status,dict(detail=dict(reason='storage_unavailable'))
    refused=False
    try:
        AuroraSessions(cp.ctx).list_sessions(SessionQuery())
    except PersistenceError:
        refused=True
    assert refused, 'Unknown CP outcome must refuse rather than return empty'
    assert len(cp.requests)==1

@pytest.mark.parametrize('window',[SessionWindow(limit=0),SessionWindow(limit=None),SessionWindow(limit=1,offset=1),SessionWindow(limit=10,offset=40)])
@pytest.mark.parametrize('pins',[False,True])
def test_page_and_pin_backfill_match_original(cp,window,pins):
    with database('pin') as conn:
        cp.value=wire(conn);expected=helpers.original(conn).list_sessions(SessionQuery(include_pinned=pins),window)
    assert AuroraSessions(cp.ctx).list_sessions(SessionQuery(include_pinned=pins),window)==expected


@pytest.mark.parametrize('body',[
    ' '+ 'x'*100, 'hello\nworld', '',
    SUMMARY_PREFIX+'context',
    SUMMARY_PREFIX+'context'+_SUMMARY_END_MARKER+'typed request',
    'prior request'+_MERGED_SUMMARY_DELIMITER+SUMMARY_PREFIX+'context',
    _MERGED_PRIOR_CONTEXT_HEADER+'prior request'+_MERGED_SUMMARY_DELIMITER+SUMMARY_PREFIX+'context',
])
def test_preview_original_carriers_and_head_excerpt(cp,body):
    with database('normal') as conn:
        conn.execute('UPDATE messages SET content=?',(body,))
        cp.value=wire(conn);repo=helpers.original(conn)
        holder=repo._store.holder();holder.flush_token_counts=lambda:None;repo._store.holder=lambda:holder
        expected=repo.summary('old')
    assert AuroraSessions(cp.ctx).summary('old')==expected


@pytest.mark.parametrize('body',[
    'before\x00after', '\x00'+SUMMARY_PREFIX+'context',
    ('  '+SUMMARY_PREFIX+'context').encode(),
    ('prior'+_MERGED_SUMMARY_DELIMITER+SUMMARY_PREFIX+'context').encode(),
    'é'*80, '\t\r\n x', 'A%_\\B',
])
def test_raw_preview_storage_and_nul_match_original(cp,body):
    with database('normal') as conn:
        conn.execute('UPDATE messages SET content=?',(body,))
        cp.value=wire(conn);repo=helpers.original(conn)
        holder=repo._store.holder();holder.flush_token_counts=lambda:None;repo._store.holder=lambda:holder
        expected=repo.summary('old')
    assert AuroraSessions(cp.ctx).summary('old')==expected


@pytest.mark.parametrize('raw',[
    '{bad', '[]', 'null', '{"session_id":"old","lineage":[]}',
    '{"session_id":"old","lineage":["old","new"]}',
    '{"session_id":"old","lineage":["old","new"],"lineage":["old"]}',
    '{"session_id":"old","lineage":["old"],"lineage":["old","new"]}',
])
def test_raw_receipt_index_predicate_and_body_match_original(cp,raw):
    with database('normal') as conn:
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:old',raw))
        cp.value=wire(conn);repo=helpers.original(conn)
        expected=repo.list_sessions(SessionQuery(),SessionWindow(limit=None))
    assert AuroraSessions(cp.ctx).list_sessions(SessionQuery(),SessionWindow(limit=None))==expected


@pytest.mark.parametrize('title',['prefix\x00hidden','prefix','prefix-long',b'prefix\x00hidden',
    'A%_B', 'A\\B', 'AN-94', 'AN:94', 'É', b'X\xc2'+b'\x80'*6+b'Y', b'prefix\xffhidden'])
@pytest.mark.parametrize('needle',['hidden','prefix','prefix\x00hidden','%_', '\\', '\x00',
    'prefix\x00', 'an94', 'é', '\ufffd'])
def test_search_like_nul_and_literal_wildcards(cp,title,needle):
    with database('normal') as conn:
        conn.execute('UPDATE sessions SET title=?',(title,))
        cp.value=wire(conn)
        query=SessionQuery(order=SessionOrder.LAST_ACTIVE,search_text=needle)
        expected=helpers.original(conn).list_sessions(query,SessionWindow(limit=None))
    assert AuroraSessions(cp.ctx).list_sessions(query,SessionWindow(limit=None))==expected


@pytest.mark.parametrize('sid',['prefix\x00hidden','prefix','xprefix','prefix-long','A%_B','A\\B','É'])
@pytest.mark.parametrize('needle',['hidden','prefix','prefix\x00hidden','%_', '\\', '\x00', 'é'])
def test_id_query_uses_escaped_like_not_python_membership(cp,sid,needle):
    with database('normal') as conn:
        conn.execute('DELETE FROM messages')
        conn.execute('DELETE FROM sessions')
        conn.execute('INSERT INTO sessions(id,source,started_at) VALUES(?,?,?)',(sid,'local',1700000001.))
        cp.value=wire(conn)
        query=SessionQuery(order=SessionOrder.LAST_ACTIVE,id_query=needle)
        expected=helpers.original(conn).list_sessions(query,SessionWindow(limit=None))
    assert AuroraSessions(cp.ctx).list_sessions(query,SessionWindow(limit=None))==expected
