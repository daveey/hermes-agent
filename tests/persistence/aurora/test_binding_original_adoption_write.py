"""Whole public adoption writer vs actual original SQLite transaction oracle."""
import copy
import hashlib
import json
import sqlite3
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneClient
from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.authority.bindings import local_session_id
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests._fixtures.persistence_sqlite.authority._local import adopt_untracked_compression
from persistence.authority.receipt_codec import binding_record, receipt_of
from tests.persistence.aurora.test_binding_original_cells import tagged
from tests.persistence.aurora.test_session_records_physical import row, COLUMNS
from tests.persistence.aurora.worker_graph_helpers import empty
from tests.persistence.aurora import worker_graph_helpers as snapshot_helpers

owned_graph = snapshot_helpers.owned_graph

_SQLITE=sqlite3.connect
PATH='/v1/coordination/runtime/sessions/original-cells/adoption/transition/'
POLICY='gateway.local_policy.v1:'


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def cut(state):
    value=dict(sessions=[{key: ['integer',value] if type(value) is bool else tagged(value)
                          for key,value in item.items()} for item in state.rows])
    value.update(messages=copy.deepcopy(state.messages),receipts=copy.deepcopy(state.receipts),routing=copy.deepcopy(state.routing))
    return value


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@pytest.fixture
def cp(tmp_path,monkeypatch):
    for alias in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(alias,'http://127.0.0.1:4')
    sid=local_session_id('profile','human','request')
    receipt=dict(profile_id='profile',principal_id='human',request_id='request',session_id=sid,route='route',
                 entry=dict(session_id=sid,keep='entry\x00🌊'),policy={},lineage=[sid])
    state=SimpleNamespace(sid=sid,expected=binding_record(receipt),
        rows=[row(sid,0,runtime_revision=4,runtime_generation=1,end_reason='compression',model_config=None,
                  chat_id=sid,user_id='human',session_key='route'),
              row('tip',1,runtime_revision=0,runtime_generation=0,parent_session_id=sid,
                  chat_id=sid,user_id='human',session_key='route',model_config=None)],
        messages=[],receipts=[dict(key=POLICY+sid,value=canonical(receipt))],
        routing=[dict(scope='',session_key='route',entry_json='{"session_id":"wrong","session_id":'+json.dumps(sid)+',"keep":1}')],
        revisions=dict(metadata=2,authority=3,ledger=4,workers=5),requests=[],read_reply=None,replace_reply=None,
        override=None,conflicts=0,before_conflict=None,commits=0,epoch=7)
    home=tmp_path/'physical-owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            return None
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state.requests.append((self.path,body))
            assert self.headers['Authorization']=='Bearer owned-fixture'
            assert body['install_id']=='a'*32 and body['profile_home']==str(home)
            if '/worker-graph/' in self.path:
                legacy=empty()
                legacy['authority']['epochs']=[dict(singleton=1,epoch=7,instance_id='fixture')]
                status,payload=200,legacy if self.path.endswith('/read') else dict(revisions={k:1 for k in legacy['revisions']})
            elif self.path==PATH+'read':
                value=cut(state)
                status,payload=state.read_reply or (200,state.override if state.override is not None else dict(
                    original=value,revisions=copy.deepcopy(state.revisions),cut=digest(value)))
                if body['epoch']!=state.epoch:
                    status,payload=409,dict(detail=dict(reason='stale_epoch'))
            else:
                assert self.path==PATH+'replace'
                if state.conflicts:
                    state.conflicts-=1
                    if state.before_conflict:
                        state.before_conflict(state)
                    status,payload=409,dict(detail=dict(reason='revision_conflict'))
                elif body['expected_revisions']!=state.revisions or body['expected_cut']!=digest(cut(state)):
                    status,payload=409,dict(detail=dict(reason='revision_conflict'))
                else:
                    saved=json.loads(state.receipts[0]['value'])
                    candidate=json.loads(body['receipt_json'])
                    assert candidate == dict(saved, lineage=candidate['lineage'],
                        entry=dict(saved['entry'],session_id=candidate['entry']['session_id']))
                    state.receipts[0]['value']=body['receipt_json']
                    state.routing[0]['entry_json']=body['routing_json']
                    state.rows[0]['runtime_revision']+=1
                    state.revisions['authority']+=1
                    state.commits+=1
                    status,payload=200,dict(revisions=copy.deepcopy(state.revisions),runtime_revision=state.rows[0]['runtime_revision'])
                if state.replace_reply is not None:
                    status,payload=state.replace_reply
            if status==0:
                self.close_connection=True
                self.connection.close()
                return
            encoded=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
            self.send_response(status);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(encoded)));self.end_headers();self.wfile.write(encoded)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='owned-fixture'))
    owner=Owner('a'*32,str(home))
    transaction=GraphTransaction(CoordinationClient(transport,owner),read_only=False)
    ctx=Context(transport,ProfileScope(profile_dir=home,name='not-the-owner'),False,coordination_owner=owner)
    state.transaction,state.ctx=transaction,ctx
    state.bindings=CPBindings(transaction,ctx)
    def veto(*args,**kwargs):
        pytest.fail('Runtime SQLite connection, including memory, is forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:
        yield state
    finally:
        transport.close();server.shutdown();server.server_close();thread.join(5)
        assert not thread.is_alive()


def oracle(cp):
    with _SQLITE(':memory:') as conn:
        conn.row_factory=sqlite3.Row
        # Affinities follow the original identity/config columns. Numeric
        # timestamps remain untyped so storage-class comparisons are observable.
        text={'id','parent_session_id','model_config','end_reason','source','created_source','session_key','chat_id','user_id'}
        columns=[key+' TEXT' if key in text else key for key in COLUMNS]
        conn.execute('CREATE TABLE sessions('+','.join(columns)+')')
        conn.execute('CREATE TABLE messages(session_id TEXT,timestamp)')
        conn.execute('CREATE INDEX idx_messages_session ON messages(session_id)')
        conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT)')
        conn.execute('CREATE TABLE gateway_routing(scope TEXT,session_key TEXT,entry_json TEXT)')
        conn.execute('CREATE TABLE runtime_epoch(singleton,epoch)');conn.execute('INSERT INTO runtime_epoch VALUES(1,7)')
        conn.executemany('INSERT INTO sessions VALUES('+','.join('?' for _ in COLUMNS)+')',
                         [tuple(item[key] for key in COLUMNS) for item in cp.rows])
        conn.executemany('INSERT INTO state_meta VALUES(?,?)',[tuple(item.values()) for item in cp.receipts])
        conn.executemany('INSERT INTO gateway_routing VALUES(?,?,?)',[tuple(item.values()) for item in cp.routing])
        holder=SimpleNamespace(_execute_write=lambda fn:fn(conn))
        adopt_untracked_compression(holder,epoch=7,session_id=cp.sid,expected=cp.expected)
        return (conn.execute('SELECT value FROM state_meta WHERE key=?',(POLICY+cp.sid,)).fetchone()[0],
                conn.execute("SELECT entry_json FROM gateway_routing WHERE scope='' AND session_key='route'").fetchone()[0],
                conn.execute('SELECT runtime_revision FROM sessions WHERE id=?',(cp.sid,)).fetchone()[0])


def invoke(cp,**changes):
    cp.bindings.adopt_untracked_compression(epoch=changes.get('epoch',7),session_id=cp.sid,expected=changes.get('expected',cp.expected))


def result(cp):
    return cp.receipts[0]['value'],cp.routing[0]['entry_json'],cp.rows[0]['runtime_revision']


def test_actual_public_write_matches_original_sqlite_atomic_transaction(cp):
    expected=oracle(cp)
    invoke(cp)
    assert result(cp)==expected
    assert cp.commits==1 and cp.rows[0]['runtime_revision']==5
    assert [path for path,body in cp.requests]==[PATH+'read',PATH+'replace']
    assert cp.requests[1][1]['expected_revisions']==dict(metadata=2,authority=3,ledger=4,workers=5)
    invoke(cp)
    assert cp.commits==1 and result(cp)==expected  # stale expected receipt is a no-op


@pytest.mark.parametrize('referenced', [False, True])
def test_snapshot_aware_adoption_preserves_saved_policy_representation(cp, owned_graph, referenced):
    from persistence.aurora.coordination_cp.receipt_storage import ReceiptStorage
    from persistence.aurora.coordination_cp.snapshots import Snapshots

    codec = ReceiptStorage(Snapshots(owned_graph.remote.transport))
    inline = receipt_of(cp.expected)
    inline['policy'] = {'config_json': '{ "frozen": "🌊" }'}
    cp.expected = binding_record(inline)
    text = canonical(inline)
    stored = codec.policy(text, write=True) if referenced else text
    cp.receipts[0]['value'] = stored
    cp.transaction.client.receipts = codec
    invoke(cp)
    assert cp.commits == 1
    assert json.loads(cp.receipts[0]['value'])['policy'] == json.loads(stored)['policy']
    assert cp.requests[1][1]['expected_cut'] != ''


@pytest.mark.parametrize('field,value',[('chat_id','foreign'),('user_id','foreign'),('session_key',None),('user_id','')])
def test_foreign_original_identity_is_noop_not_adopted(cp,field,value):
    cp.rows[-1][field]=value
    expected=oracle(cp)
    invoke(cp)
    assert result(cp)==expected and cp.commits==0
    assert [path for path,body in cp.requests]==[PATH+'read']


@pytest.mark.parametrize('kind',['route_moved','no_child','fork','expected_changed'])
def test_supported_noop_branches_preserve_bytes_revision_and_route(cp,kind):
    if kind=='route_moved': cp.routing[0]['entry_json']='{"session_id":"other"}'
    elif kind=='no_child': cp.rows.pop();cp.rows[0]['end_reason']=None
    elif kind=='fork': cp.rows[-1]['model_config']='{"_branched_from":"root"}'
    else: cp.expected=replace(cp.expected,request_id='other')
    expected=oracle(cp)
    invoke(cp)
    assert result(cp)==expected and cp.commits==0
    assert [path for path,body in cp.requests]==[PATH+'read']


def test_chain_longer_than_legacy_batch_is_one_atomic_public_write(cp):
    for index in range(110):
        cp.rows[-1]['end_reason']='compression'
        cp.rows.append(row('next-'+str(index),index+2,runtime_revision=0,runtime_generation=0,
            parent_session_id=cp.rows[-1]['id'],chat_id=cp.sid,user_id='human',session_key='route',model_config=None))
    expected=oracle(cp)
    invoke(cp)
    assert result(cp)==expected and cp.commits==1 and len(cp.requests)==2


@pytest.mark.parametrize('field,value',[('model_config','{"_delegate_from":"other"}'),('source','tool'),
    ('model_config','{"_reset_from":"other"}'),('model_config','{"_branched_from":null,"_branched_from":"fork"}')])
def test_original_selection_not_projected_child_or_last_json_duplicate(cp,field,value):
    cp.rows[-1][field]=value
    expected=oracle(cp)
    invoke(cp)
    assert result(cp)==expected
    assert cp.commits==(expected[2]!=4)


@pytest.mark.parametrize('status,payload',[(409,{'detail':{'reason':'storage_unavailable'}}),(409,{'detail':{'reason':'owner_mismatch'}}),
    (503,{'detail':'dead CP'}),(0,b''),(200,{})])
def test_failed_read_never_touches_sqlite_or_replays_or_writes(cp,status,payload):
    cp.read_reply=status,payload
    before=result(cp)
    with pytest.raises(PersistenceError): invoke(cp)
    assert result(cp)==before and cp.commits==0
    assert [path for path,body in cp.requests]==[PATH+'read']


@pytest.mark.parametrize('status,payload',[(503,{'detail':'unknown'}),(0,b''),(200,{}),
    (200,{'revisions':dict(metadata=2,authority=4,ledger=4,workers=5),'runtime_revision':True}),
    (200,{'revisions':dict(metadata=3,authority=4,ledger=4,workers=5),'runtime_revision':5})])
def test_unknown_committed_write_never_replays(cp,status,payload):
    cp.replace_reply=status,payload
    with pytest.raises(PersistenceError): invoke(cp)
    assert cp.commits==1
    assert [path for path,body in cp.requests]==[PATH+'read',PATH+'replace']


@pytest.mark.parametrize('reason',['revision_conflict','owner_mismatch','storage_unavailable','stale_epoch'])
def test_unproven_local_refusal_cannot_be_replayed(cp,monkeypatch,reason):
    original=cp.transaction.client.call
    attempts=[]
    def call(path,**body):
        attempts.append(path)
        if path.endswith('/replace'):
            raise AuthorityRefusal(reason)
        return original(path,**body)
    monkeypatch.setattr(cp.transaction.client,'call',call)
    with pytest.raises(PersistenceError): invoke(cp)
    assert len(attempts)==2 and cp.commits==0


def test_proven_conflict_reobserves_original_identity_before_reduction(cp):
    cp.conflicts=1
    cp.before_conflict=lambda state:state.rows[-1].update(user_id='foreign')
    before=result(cp)
    invoke(cp)
    assert result(cp)==before and cp.commits==0
    assert [path for path,body in cp.requests]==[PATH+'read',PATH+'replace',PATH+'read']


def test_proven_conflict_success_recomputes_and_commits_once(cp):
    cp.conflicts=1
    invoke(cp)
    assert cp.commits==1 and cp.rows[0]['runtime_revision']==5
    assert [path for path,body in cp.requests]==[PATH+'read',PATH+'replace',PATH+'read',PATH+'replace']


def test_conflict_budget_is_bounded_and_uncommitted(cp):
    cp.conflicts=5
    with pytest.raises(PersistenceError,match='revision_conflict'): invoke(cp)
    assert cp.commits==0 and len(cp.requests)==8


@pytest.mark.parametrize('readonly,closed',[(True,False),(False,True)])
def test_readonly_closed_handles_refuse_before_network(cp,readonly,closed):
    cp.transaction.read_only=readonly
    if closed: cp.transaction.close()
    with pytest.raises(PersistenceError): invoke(cp)
    assert cp.requests==[] and cp.commits==0


@pytest.mark.parametrize('epoch',[1,6,8])
def test_stale_epoch_is_checked_even_for_no_adoptable_child(cp,epoch):
    cp.rows.pop();cp.rows[0]['end_reason']=None
    with pytest.raises(PersistenceError,match='stale_epoch'): invoke(cp,epoch=epoch)
    assert cp.commits==0 and len(cp.requests)==1


@pytest.mark.parametrize('revision',[None,True,'4',-1,2**63-1])
def test_bad_original_logical_revision_never_publishes(cp,revision):
    cp.rows[0]['runtime_revision']=revision
    with pytest.raises(PersistenceError): invoke(cp)
    assert cp.commits==0 and len(cp.requests)==1


@pytest.mark.parametrize('field',['runtime_revision','chat_id','user_id','source_row_order'])
def test_incomplete_full_original_is_not_an_empty_noop(cp,field):
    value=cut(cp);value['sessions'][0].pop(field)
    cp.override=dict(original=value,revisions=cp.revisions,cut=digest(value))
    with pytest.raises(PersistenceError): invoke(cp)
    assert cp.commits==0 and len(cp.requests)==1
