"""Public replacement modes, original SQLite transaction oracle, owned HTTP."""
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
from persistence.aurora.coordination_cp import transaction
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.core.errors import PersistenceError, TurnLeaseLost, CompressionInProgress, CompressionClosed
from tests._fixtures.persistence_sqlite._schema_ddl import SCHEMA_SQL, DEFERRED_INDEX_SQL
from persistence.conversation.transcript.records import _message_dict
from tests._fixtures.persistence_sqlite.conversation._store.messages import replace_messages
from tests.persistence.aurora import test_transcript_physical_write as old

_SQLITE=sqlite3.connect
loopback_only=old.loopback_only
PATH='/v1/coordination/runtime/transcript/edit/'


def database():
    conn=_SQLITE(':memory:');conn.row_factory=sqlite3.Row
    conn.executescript(SCHEMA_SQL+DEFERRED_INDEX_SQL)
    conn.execute("INSERT INTO sessions(id,source,started_at) VALUES('root','cli',1700000000),('other','cli',1700000000)")
    for sid,active,compacted,content,uid in [('root',1,0,'kept','first'),('root',1,0,'dropped','second'),('root',0,1,'archive','third'),('other',1,0,'unrelated','other')]:
        conn.execute('INSERT INTO messages(session_id,role,content,timestamp,active,compacted,message_uid) VALUES(?,?,?,?,?,?,?)',
                     (sid,'user',content,42.,active,compacted,uid))
    conn.execute("UPDATE sessions SET message_count=2,tool_call_count=0 WHERE id='root'")
    conn.execute("UPDATE sqlite_sequence SET seq=19 WHERE name='messages'")
    return conn


def rows(conn):
    return [dict(r) for r in conn.execute('SELECT rowid AS source_row_order,* FROM sessions ORDER BY rowid')], [dict(r) for r in conn.execute('SELECT * FROM messages ORDER BY id')]


def wire(state):
    return dict(transcript=dict(original=dict(sessions=[{k:old.tagged(v) for k,v in r.items()} for r in state.sessions],
        messages=[dict(session_id=r['session_id'],timestamp=old.tagged(r['timestamp'])) for r in state.messages],receipts=[],routing=[]),
        messages=[{k:old.tagged(v) for k,v in r.items()} for r in state.messages],sequence=state.sequence),
        workers=state.workers,native_lease=state.native_lease)


@pytest.fixture
def cp(tmp_path,monkeypatch):
    with database() as conn:sessions,messages=rows(conn)
    state=SimpleNamespace(sessions=sessions,messages=messages,sequence=19,
        workers={k:[] for k in ('executions','receipts','turn_leases','compression_locks','handoffs')},native_lease=None,
        revisions=dict(metadata=2,authority=3,ledger=4,workers=5),requests=[],commits=0,reply=None,conflicts=0,read_reply=None)
    home=tmp_path/'owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):return None
        def do_GET(self):
            self.respond(200,dict(messages=[],has_more=False))
        def do_PUT(self):
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            self.respond(200,dict(session=dict(id='root',source='cli')))
        def do_PATCH(self):
            # Legacy projection-only config writer acknowledges without touching
            # the physical source cut. This makes baseline failures behavioral.
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            self.respond(200,dict(updated=True,session_id='root'))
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
            if '/records/hydrated/' in self.path:
                value=wire(state)['transcript']['original'] | dict(prompts=[],prompt_revision=0)
                self.respond(200,value);return
            if self.path.endswith('/original-cells/records/read'):
                self.respond(*(state.read_reply or (200,wire(state)['transcript']['original'])));return
            if self.path.endswith('/original-cells/read'):
                columns=('id','parent_session_id','end_reason','model_config','source','created_source','session_key','ended_at','started_at','last_activity_at')
                original=wire(state)['transcript']['original']
                self.respond(200,dict(sessions=[{k:r[k] for k in columns} for r in original['sessions']],messages=original['messages'],receipts=[]));return
            if self.path==old.PATH+'read':
                value=wire(state)['transcript']
                self.respond(*(state.read_reply or (200,dict(source=value,revisions=copy.deepcopy(state.revisions),cut=old.digest(value)))))
                return
            if self.path==PATH+'session/read':
                value=next((r for r in wire(state)['transcript']['original']['sessions'] if r['id']==['text',body['session_id']]),None)
                self.respond(*(state.read_reply or (200,dict(session=value,revisions=copy.deepcopy(state.revisions),cut=old.digest(value)))))
                return
            if self.path==PATH+'session/patch':
                if state.conflicts:
                    state.conflicts-=1;state.revisions['authority']+=1
                    self.respond(409,dict(detail=dict(reason='revision_conflict')));return
                from persistence.aurora.coordination_cp.original_cells import scalar
                for row in state.sessions:
                    if row['id']==body['session_id']:
                        row.update({k:scalar(v) for k,v in body['changes'].items()})
                state.revisions['authority']+=1;state.commits+=1
                self.respond(*(state.reply or (200,dict(revisions=copy.deepcopy(state.revisions)))));return
            if self.path==PATH+'read':
                value=wire(state);self.respond(*(state.read_reply or (200,dict(source=value,revisions=copy.deepcopy(state.revisions),cut=old.digest(value)))));return
            if self.path==PATH+'replace':
                if state.conflicts:
                    state.conflicts-=1;state.revisions['authority']+=1
                    self.respond(409,dict(detail=dict(reason='revision_conflict')));return
                from persistence.aurora.coordination_cp.original_cells import scalar
                state.sessions[:]=[{k:scalar(v) for k,v in body['session'].items()} if r['id']==body['session_id'] else r for r in state.sessions]
                state.messages[:]=sorted([r for r in state.messages if r['session_id']!=body['session_id']]+[
                    {k:scalar(v) for k,v in r.items()} for r in body['messages']],key=lambda r:r['id'])
                state.revisions['authority']+=1
                state.revisions['workers']+=int(state.workers!=body['workers'])
                state.workers=body['workers'];state.native_lease=body['native_lease'];state.sequence=body['sequence'];state.commits+=1
                self.respond(*(state.reply or (200,dict(revisions=copy.deepcopy(state.revisions)))));return
            # Baseline public projection writer is deliberately a successful,
            # lossy non-transactional path, not a test collection/import failure.
            self.respond(200,dict(message=dict(id=99,message_uid='legacy')))
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture'))
    state.ctx=Context(transport,ProfileScope(profile_dir=home,name='not-owner'),False,coordination_owner=Owner('a'*32,str(home)))
    state.repo=AuroraMessages(state.ctx)
    def veto(*a,**k):pytest.fail('Runtime SQLite including memory is forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:yield state
    finally:
        transport.close();server.shutdown();server.server_close();thread.join(5);assert not thread.is_alive()


def oracle(mode,messages):
    with database() as conn:
        holder=SimpleNamespace(_execute_write=lambda fn:fn(conn))
        items=[_message_dict(m) for m in messages]
        replace_messages(holder,'root',items,active_only=mode is ReplaceMode.PRESERVE_EXISTING_ARCHIVE,
                         archive_dropped=mode is ReplaceMode.ARCHIVE_DROPPED)
        return rows(conn),conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0],items


@pytest.mark.parametrize('mode',list(ReplaceMode))
@pytest.mark.parametrize('kind',['empty','divergent','prefix','tools','checkpoint'])
def test_all_replace_modes_match_original_transaction(cp,mode,kind):
    groups={
        'empty':[],
        'divergent':[NewMessage(role='user',content='new',timestamp=43.,message_uid='new')],
        'prefix':[NewMessage(role='user',content=' kept ',message_uid='first'),NewMessage(role='assistant',content='replacement',timestamp=44.,message_uid='replacement')],
        'tools':[NewMessage(role='assistant',content='call',tool_calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{}'}},),tool_call_uids={'call':'call-uid'},timestamp=43.,message_uid='call-message')],
        'checkpoint':[NewMessage(role='assistant',content='old',codex_reasoning_items=[{'type':'compaction','encrypted_content':'a'}],timestamp=43.,message_uid='older'),NewMessage(role='assistant',content='new',codex_reasoning_items=[{'type':'compaction','encrypted_content':'b'}],timestamp=44.,message_uid='newer')],
    }
    messages=groups[kind]
    # Explicit timestamps make the original oracle and detached transition see
    # identical caller facts; missing timestamps are covered with frozen clocks.
    messages=[replace(m,timestamp=42. if m.timestamp is None else m.timestamp) for m in messages]
    expected,sequence,items=oracle(mode,messages)
    result=cp.repo.replace_transcript('root',messages,mode)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and cp.commits==1
    assert [int(r.id) for r in result.rows]==[m['_row_id'] for m in items]
    assert [r.db_row_snapshot for r in result.rows]==[m.get('_db_row_snapshot') for m in items]


@pytest.mark.parametrize('native',[False,True])
def test_destructive_replace_refuses_live_lease_atomically(cp,native):
    lease=dict(conversation_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)
    if native:cp.native_lease=lease | dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    before=copy.deepcopy(wire(cp))
    with pytest.raises(TurnLeaseLost):cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED,reject_active_turn_lease=True)
    assert wire(cp)==before and cp.commits==0


def test_live_compression_lock_refuses(cp):
    cp.workers['compression_locks']=[dict(session_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)]
    with pytest.raises(CompressionInProgress):cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED,reject_active_turn_lease=True)
    assert cp.commits==0


def test_closed_compression_refuses(cp):
    cp.sessions[0].update(ended_at=43.,end_reason='compression')
    with pytest.raises(CompressionClosed):cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    assert cp.commits==0


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_outcome_is_never_replayed(cp,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError):cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==1


def test_proven_conflict_recomputes_fresh_plan(cp):
    cp.conflicts=1
    cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==2 and cp.commits==1
    assert writes[1]['expected_revisions']['authority']==writes[0]['expected_revisions']['authority']+1


def test_shared_owner_contention_does_not_drop_the_fifth_save(cp):
    cp.conflicts=7
    cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==8 and cp.commits==1
    assert [b['expected_revisions']['authority'] for b in writes]==list(range(3,11))
    assert all(not r['active'] for r in cp.messages if r['session_id']=='root')


def test_continuous_contention_still_refuses_without_commit(cp,monkeypatch):
    waits=[]
    monkeypatch.setattr(transaction.time,'sleep',waits.append)
    cp.conflicts=100
    before=copy.deepcopy(wire(cp))
    with pytest.raises(PersistenceError) as caught:
        cp.repo.replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    assert caught.value.reason=='revision_conflict'
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==16
    assert len(waits)==15 and cp.commits==0 and wire(cp)==before
    assert hasattr(caught.value,'transcript_plan_result')


def test_read_only_refuses_before_observation(cp):
    with pytest.raises(PersistenceError):AuroraMessages(replace(cp.ctx,read_only=True)).replace_transcript('root',[],ReplaceMode.ARCHIVE_DROPPED)
    assert not cp.requests


@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_readiness_and_owner_refusals_do_not_write_or_fall_back(cp,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):cp.repo.replace_transcript('root',[],ReplaceMode.DESTRUCTIVE)
    assert cp.commits==0 and not [p for p,b in cp.requests if p==PATH+'replace']


@pytest.mark.parametrize('fault',['cut','missing_worker','bad_sequence','native_holder','native_clock'])
def test_malformed_cut_is_refused_before_mutation(cp,fault):
    value=copy.deepcopy(wire(cp))
    edits={
        'cut':lambda:None,
        'missing_worker':lambda:value['workers'].pop('turn_leases'),
        'bad_sequence':lambda:value['transcript'].update(sequence=True),
        'native_holder':lambda:value.update(native_lease=dict(session_id='root',conversation_id='root',holder=7,acquired_at=1.,expires_at=2.)),
        'native_clock':lambda:value.update(native_lease=dict(session_id='root',conversation_id='root',holder='opaque',acquired_at=True,expires_at=2.)),
    }
    edits[fault]()
    cp.read_reply=200,dict(source=value,revisions=copy.deepcopy(cp.revisions),cut='0'*64 if fault=='cut' else old.digest(value))
    with pytest.raises(PersistenceError):cp.repo.replace_transcript('root',[],ReplaceMode.DESTRUCTIVE)
    assert cp.commits==0
