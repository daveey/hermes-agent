"""Public transcript writer over owned HTTP, original SQLite clear oracle."""
import copy
import hashlib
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
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store.messages import clear_messages
from tests.persistence.aurora.test_binding_original_cells import tagged
from tests.persistence.aurora.test_session_records_physical import row

_SQLITE = sqlite3.connect


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    import ipaddress
    import socket
    for alias in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(alias,'http://127.0.0.1:4')
    original_connect = socket.socket.connect
    original_ex = socket.socket.connect_ex
    def check(address):
        if isinstance(address, tuple):
            host=address[0]
            assert host=='localhost' or ipaddress.ip_address(host).is_loopback, 'Nonloopback socket forbidden'
    def connect(sock,address):
        check(address)
        return original_connect(sock,address)
    def connect_ex(sock,address):
        check(address)
        return original_ex(sock,address)
    monkeypatch.setattr(socket.socket,'connect',connect)
    monkeypatch.setattr(socket.socket,'connect_ex',connect_ex)


PATH='/v1/coordination/runtime/transcript/'
COLUMNS=('id','session_id','role','content','tool_call_id','tool_calls','tool_name','effect_disposition',
    'timestamp','token_count','finish_reason','reasoning','reasoning_content','reasoning_details',
    'codex_reasoning_items','codex_message_items','platform_message_id','observed','_compressed_summary',
    'active','compacted','api_content','display_kind','display_metadata','display_identity','display_order',
    'message_uid','absorbed_message_uids','tool_call_uids','tool_call_uid')


def source(state):
    return dict(original=dict(sessions=[{k:tagged(v) for k,v in r.items()} for r in state.sessions],
        messages=[dict(session_id=r['session_id'],timestamp=tagged(r['timestamp'])) for r in state.messages],
        receipts=[],routing=[]),messages=[{k:tagged(v) for k,v in r.items()} for r in state.messages],sequence=19)


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


@pytest.fixture
def cp(tmp_path,monkeypatch):
    for alias in ('HERMES_CONTROL_PLANE_URL','HERMES_AURORA_CP_URL','AURORA_CP_URL','HERMES_CP_URL'):
        monkeypatch.setenv(alias,'http://127.0.0.1:4')
    def msg(mid,sid,active):
        return dict.fromkeys(COLUMNS) | dict(id=mid,session_id=sid,role='user',content='raw\x00🌊',timestamp=-0.,
            active=active,compacted=1-active,display_metadata='{"k":1,"k":2}',display_identity=b'\x00\xff')
    state=SimpleNamespace(sessions=[row('root',0,message_count=9,tool_call_count=4),row('other',1)],
        messages=[msg(3,'root',0),msg(7,'root',1),msg(12,'other',1)],
        revisions=dict(metadata=2,authority=3,ledger=4,workers=5),requests=[],commits=0,conflicts=0,
        read_override=None,write_reply=None,read_reply=None)
    home=tmp_path/'owner'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):
            return None
        def do_GET(self):
            from urllib.parse import urlsplit,parse_qs
            parts=urlsplit(self.path);query=parse_qs(parts.query)
            sid=parts.path.split('/')[3]
            if parts.path in (f'/v1/sessions/{sid}/messages/around', f'/v1/sessions/{sid}/timeline'):
                # The old projected consumers have different valid GET routes.
                # Serve a deterministic lossy reply, not an unrelated socket error.
                data=json.dumps(dict(messages=[],entries=[],pagination={},has_more=False)).encode()
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
                return
            assert parts.path==f'/v1/sessions/{sid}/messages'
            offset=int(query.get('offset',['0'])[0]);limit=int(query.get('limit',['500'])[0])
            after_id=int(query.get('after_id',['-9223372036854775809'])[0])
            rows=[dict(id=r['id'],session_id=sid,role=r['role'],content='projection',
                       metadata={'active':bool(r['active']),'compacted':bool(r['compacted'])})
                  for r in state.messages if r['session_id']==sid and r['id']>after_id]
            latest=query.get('order')==['latest']
            if latest:rows.reverse()
            page=rows[offset:offset+limit]
            if latest:page.reverse()
            data=json.dumps(dict(messages=page,has_more=offset+limit<len(rows))).encode()
            self.send_response(200);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if missing_conditional(self, body, state):
                return
            state.requests.append((self.path,body))
            assert body['install_id']=='a'*32 and body['profile_home']==str(home)
            assert self.headers['Authorization']=='Bearer fixture'
            if self.path=='/v1/coordination/runtime/latest':
                status,payload=200,dict(epoch=7,revision=state.revisions['authority'],instance_id='fixture')
            elif self.path=='/v1/coordination/runtime/sessions/original-cells/read':
                columns=('id','parent_session_id','end_reason','model_config','source','created_source',
                         'session_key','ended_at','started_at','last_activity_at')
                original=source(state)['original']
                status,payload=200,dict(sessions=[{k:r[k] for k in columns} for r in original['sessions']],
                                        messages=original['messages'],receipts=[])
            elif self.path==PATH+'read':
                value=source(state)
                status,payload=state.read_reply or (200,state.read_override or dict(source=value,
                    revisions=copy.deepcopy(state.revisions),cut=digest(value)))
            else:
                assert self.path==PATH+'clear'
                if state.conflicts:
                    state.conflicts-=1
                    state.revisions['authority']+=1
                    status,payload=409,dict(detail=dict(reason='revision_conflict'))
                else:
                    exists=any(r['id']==body['session_id'] for r in state.sessions)
                    if exists:
                        state.messages[:]=[r for r in state.messages if r['session_id']!=body['session_id']]
                        for r in state.sessions:
                            if r['id']==body['session_id']:
                                r.update(message_count=0,tool_call_count=0)
                        state.revisions['authority']+=1
                    state.commits+=1
                    status,payload=200,dict(cleared=exists,revisions=copy.deepcopy(state.revisions))
                if state.write_reply is not None:
                    status,payload=state.write_reply
            if status==0:
                self.close_connection=True;self.connection.close();return
            data=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
            self.send_response(status);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01});thread.start()
    transport=AuroraTransport(client=ControlPlaneClient(f'http://127.0.0.1:{server.server_port}',token='fixture'))
    state.ctx=Context(transport,ProfileScope(profile_dir=home,name='not-owner'),False,
                      coordination_owner=Owner('a'*32,str(home)))
    state.repo=AuroraMessages(state.ctx)
    def veto(*a,**k):
        pytest.fail('Runtime SQLite, including memory, is forbidden')
    monkeypatch.setattr(sqlite3,'connect',veto);monkeypatch.setattr(sqlite3.dbapi2,'connect',veto)
    try:
        yield state
    finally:
        transport.close();server.shutdown();server.server_close();thread.join(5)
        assert not thread.is_alive()


def oracle(cp):
    with _SQLITE(':memory:') as conn:
        conn.row_factory=sqlite3.Row
        keys=list(cp.sessions[0]);mkeys=list(COLUMNS)
        conn.execute('CREATE TABLE sessions('+','.join(keys)+')')
        conn.execute('CREATE TABLE messages('+','.join(mkeys)+')')
        conn.executemany('INSERT INTO sessions VALUES('+','.join('?' for k in keys)+')',
                         [tuple(r[k] for k in keys) for r in cp.sessions])
        conn.executemany('INSERT INTO messages VALUES('+','.join('?' for k in mkeys)+')',
                         [tuple(r[k] for k in mkeys) for r in cp.messages])
        clear_messages(SimpleNamespace(_execute_write=lambda fn:fn(conn)),'root')
        return [dict(r) for r in conn.execute('SELECT * FROM sessions')],[dict(r) for r in conn.execute('SELECT * FROM messages')]


def test_real_public_clear_matches_original_sqlite_transaction(cp):
    expected=oracle(cp)
    cp.repo.clear_transcript('root')
    assert (cp.sessions,cp.messages)==expected
    assert cp.commits==1
    assert [path for path,b in cp.requests]==['/v1/coordination/runtime/latest',PATH+'read',PATH+'clear']


def test_archived_only_history_is_deleted_even_without_active_watermark(cp):
    for message in cp.messages:
        if message['session_id']=='root':
            message.update(active=0,compacted=1)
    expected=oracle(cp)
    cp.repo.clear_transcript('root')
    assert (cp.sessions,cp.messages)==expected
    assert cp.commits==1


def test_missing_session_is_original_noop_not_foreign_fallback(cp):
    before=copy.deepcopy((cp.sessions,cp.messages,cp.revisions))
    cp.repo.clear_transcript('absent')
    assert (cp.sessions,cp.messages,cp.revisions)==before


def test_read_only_handle_makes_no_http_call(cp):
    with pytest.raises(PersistenceError):
        AuroraMessages(replace(cp.ctx,read_only=True)).clear_transcript('root')
    assert not cp.requests


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),
    (409,{'detail':{'reason':'storage_unavailable'}}),(409,{'detail':{'reason':'stale_epoch'}})])
def test_unknown_outcome_and_nonconflict_refusals_never_replay(cp,status,payload):
    cp.write_reply=status,payload
    with pytest.raises(PersistenceError):
        cp.repo.clear_transcript('root')
    assert len([p for p,b in cp.requests if p==PATH+'clear'])==1


def test_only_proven_conflict_recomputes_fresh_cut(cp):
    cp.conflicts=1
    cp.repo.clear_transcript('root')
    writes=[b for p,b in cp.requests if p==PATH+'clear']
    assert len(writes)==2 and cp.commits==1
    assert writes[1]['expected_revisions']['authority']==writes[0]['expected_revisions']['authority']+1


@pytest.mark.parametrize('fault',['extra','cut','clock','sequence_bool','sequence_behind','missing_cell','order','orphan'])
def test_malformed_original_cut_refuses_before_write(cp,fault):
    value=source(cp)
    payload=dict(source=value,revisions=copy.deepcopy(cp.revisions),cut=digest(value))
    edits = {
        'extra':lambda:payload.update(extra=1),
        'cut':lambda:payload.update(cut='0'*64),
        'clock':lambda:payload['revisions'].update(authority=True),
        'sequence_bool':lambda:value.update(sequence=True),
        'sequence_behind':lambda:value.update(sequence=2),
        'missing_cell':lambda:value['messages'][0].pop('reasoning'),
        'order':lambda:value['messages'].reverse(),
        'orphan':lambda:value['messages'][0].update(session_id=tagged('foreign')),
    }
    edits[fault]()
    if fault!='cut': payload['cut']=digest(value)
    cp.read_override=payload
    with pytest.raises(PersistenceError):
        cp.repo.clear_transcript('root')
    assert not [p for p,b in cp.requests if p==PATH+'clear']
