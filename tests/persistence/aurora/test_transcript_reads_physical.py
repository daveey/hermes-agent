"""Original public transcript projections over one physically owned source cut."""
import copy
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import ConversationRequest, TranscriptRead, TranscriptView
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.messages import SQLiteMessageRepository
from tests.persistence.aurora import test_transcript_physical_write as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


def configure(cp, kind):
    for r in cp.messages:
        r.update(display_identity=None, display_order=None, display_metadata=None,
                 _compressed_summary=0, observed=0, tool_calls=None, message_uid=None)
    cp.messages[0].update(content='question', timestamp=1.)
    cp.messages[1].update(role='assistant', content='answer', timestamp=2.)
    cp.messages[2].update(content='foreign', timestamp=3.)
    if kind == 'empty': cp.messages.clear()
    if kind == 'inactive': cp.messages[1].update(active=0, compacted=0)
    if kind == 'odd_active': cp.messages[1].update(active=2)
    if kind == 'summary': cp.messages[1].update(role='user', _compressed_summary=1)
    if kind == 'session_meta': cp.messages[1].update(role='session_meta')
    if kind == 'json_content': cp.messages[1].update(content='[{"type":"text","text":"hi"}]')
    if kind == 'tool':
        cp.messages[0].update(role='assistant', tool_calls='[{"id":"call","type":"function","function":{"name":"x","arguments":"{}"}}]', tool_call_uids='{"call":"uid"}')
        cp.messages[1].update(role='tool', tool_call_id='call', tool_name='x')
    if kind in ('lineage','branch','delegate','reset','cycle','duplicate','removed_copy'):
        cp.sessions[0].update(parent_session_id='other')
        cp.sessions[1].update(end_reason='compression')
        if kind == 'cycle': cp.sessions[1].update(parent_session_id='root')
        if kind in ('branch','delegate','reset'):
            cp.sessions[0].update(model_config='{"_'+{'branch':'branched','delegate':'delegate','reset':'reset'}[kind]+'_from":"other"}')
        if kind in ('duplicate','removed_copy'):
            cp.messages[2].update(role='assistant',content='answer',timestamp=2.,active=0,compacted=1)
            cp.messages[1].update(active=0 if kind=='removed_copy' else 1,compacted=0)
    if kind == 'reasoning':
        cp.messages[1].update(reasoning_content='',reasoning_details='[{"a":1}]',codex_message_items='[]',api_content=' byte stable ')
    if kind == 'adjacent_users': cp.messages[1].update(role='user')
    if kind == 'indexed':
        for r in cp.messages: r.update(display_order=r['id'],display_identity=b'known'+bytes([r['id']]))
    if kind == 'model_only': cp.messages[1].update(display_metadata='{"model_only":true}')
    cp.messages.sort(key=lambda r:r['id'])


def original(cp, *, read_only=True):
    conn=helpers._SQLITE(':memory:')
    conn.row_factory=sqlite3.Row
    keys=list(cp.sessions[0])
    # Full source names and affinities; no runtime connection is permitted.
    conn.execute('CREATE TABLE sessions('+','.join(k+(' TEXT' if k in ('id','parent_session_id','end_reason','model_config','source','session_key') else '') for k in keys)+')')
    conn.execute('CREATE TABLE messages('+','.join(k+(' INTEGER PRIMARY KEY' if k=='id' else ' TEXT' if k in ('session_id','content','role') else '') for k in helpers.COLUMNS)+')')
    conn.executemany('INSERT INTO sessions VALUES('+','.join('?' for _ in keys)+')',[tuple(r[k] for k in keys) for r in cp.sessions])
    conn.executemany('INSERT INTO messages VALUES('+','.join('?' for _ in helpers.COLUMNS)+')',[tuple(r[k] for k in helpers.COLUMNS) for r in cp.messages])
    conn.execute('CREATE INDEX idx_messages_session_id ON messages(session_id,id)')
    conn.execute('CREATE TABLE system_prompts(hash TEXT PRIMARY KEY,prompt TEXT)')
    conn.commit()
    def write(fn):
        result=fn(conn)
        conn.commit()
        return result
    holder=SimpleNamespace(_execute_write=write,flush_for_read=lambda:None,read_only=read_only,_conn=conn,_message_column_names_cache=set(helpers.COLUMNS),
        _read_ctx=lambda:nullcontext(conn),_read_one=lambda sql,args=():conn.execute(sql,args).fetchone(),
        _read_all=lambda sql,args=():conn.execute(sql,args).fetchall(),
        _read_retrying_ioerr=lambda fn:fn(conn),_read_ctx_with_timeout=lambda t:nullcontext(conn))
    return conn,SQLiteMessageRepository(SimpleNamespace(holder=lambda:holder))


KINDS=('normal','empty','inactive','odd_active','summary','session_meta','json_content','tool',
       'lineage','branch','delegate','reset','cycle','duplicate','removed_copy','reasoning','adjacent_users','indexed','model_only')


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('view',list(TranscriptView))
@pytest.mark.parametrize('lineage',[False,True])
def test_original_conversation_projection(cp,kind,view,lineage):
    configure(cp,kind)
    req=ConversationRequest(view=view,include_lineage=lineage,include_row_ids=True,repair_alternation=True)
    conn,repo=original(cp)
    try: expected=repo.read_conversation('root',req)
    finally: conn.close()
    result=AuroraMessages(replace(cp.ctx,read_only=True)).read_conversation('root',req)
    assert result==expected
    assert [p for p,b in cp.requests]==['/v1/coordination/runtime/latest',helpers.PATH+'read']
    assert cp.commits==0


@pytest.mark.parametrize('kind',KINDS)
def test_resume_is_one_cut_with_tip_model_and_ancestor_display(cp,kind):
    configure(cp,kind)
    conn,repo=original(cp)
    try: expected=repo.read_resume_conversations('root')
    finally: conn.close()
    assert cp.repo.read_resume_conversations('root')==expected
    assert [p for p,b in cp.requests]==['/v1/coordination/runtime/latest',helpers.PATH+'read']


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('req',[
    TranscriptRead(),TranscriptRead(view=TranscriptView.ALL),
    TranscriptRead(view=TranscriptView.ALL,include_lineage=True),
    TranscriptRead(limit=0),TranscriptRead(limit=1),TranscriptRead(limit=1,latest=True),
    TranscriptRead(limit=1,offset=1),TranscriptRead(after_id=3),
    TranscriptRead(limit=-1),TranscriptRead(limit=-2,latest=True),TranscriptRead(offset=-1),
    TranscriptRead(view=TranscriptView.ALL,include_lineage=True,limit=-1,offset=-1),
])
def test_original_active_and_audit_transcript(cp,kind,req):
    configure(cp,kind)
    conn,repo=original(cp)
    try: expected=repo.read_transcript('root',req)
    finally: conn.close()
    assert cp.repo.read_transcript('root',req)==expected
    assert [p for p,b in cp.requests]==['/v1/coordination/runtime/latest',helpers.PATH+'read']


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('anchor',[3,7,12,999])
@pytest.mark.parametrize('window',[-1,0,1,10])
def test_original_anchored_windows_and_bookends(cp,kind,anchor,window):
    configure(cp,kind)
    conn,repo=original(cp)
    try:
        expected=repo.read_around('root',anchor,window=window)
        anchored=repo.read_anchored_view('root',anchor,window=window,bookend=1)
    finally: conn.close()
    assert cp.repo.read_around('root',anchor,window=window)==expected
    assert cp.repo.read_anchored_view('root',anchor,window=window,bookend=1)==anchored
    assert cp.commits==0


def public_read(repo, verb):
    if verb in ('read_prompt_page', 'read_around', 'read_anchored_view'):
        return getattr(repo,verb)('root',3)
    return getattr(repo,verb)('root')


READS=('read_conversation','read_resume_conversations','read_transcript','read_prompt_page',
       'read_session_timeline','read_around','read_anchored_view')


@pytest.mark.parametrize('verb',READS)
@pytest.mark.parametrize('status,reason',[(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_refused_or_unknown_cut_is_not_empty_and_never_retried(cp,verb,status,reason):
    cp.read_reply=status,dict(detail=dict(reason=reason))
    result=None
    try: result=public_read(cp.repo,verb)
    except PersistenceError as exc: result=exc
    assert isinstance(result,PersistenceError)
    assert len(cp.requests)==2 and cp.commits==0
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('verb',READS)
def test_dead_cp_never_touches_any_sqlite_path(cp,verb):
    transport=helpers.AuroraTransport(client=helpers.ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        result=None
        try:result=public_read(AuroraMessages(replace(cp.ctx,transport=transport)),verb)
        except PersistenceError as exc:result=exc
        assert isinstance(result,PersistenceError)
        assert not cp.requests and not cp.ctx.scope.profile_dir.exists()
    finally:transport.close()


@pytest.mark.parametrize('damage',['cut','clock','order','cell','orphan'])
def test_entire_cut_is_validated_before_projection(cp,damage):
    value=helpers.source(cp)
    payload=dict(source=value,revisions=copy.deepcopy(cp.revisions),cut=helpers.digest(value))
    if damage=='cut':payload['cut']='0'*64
    if damage=='clock':payload['revisions']['workers']=True
    if damage=='order':value['messages'].reverse()
    if damage=='cell':value['messages'][0].pop('observed')
    if damage=='orphan':value['messages'][0]['session_id']=helpers.tagged('foreign')
    if damage!='cut':payload['cut']=helpers.digest(value)
    cp.read_override=payload
    result=None
    try:result=cp.repo.read_transcript('root',TranscriptRead(limit=0))
    except PersistenceError as exc:result=exc
    assert isinstance(result,PersistenceError)
    assert len(cp.requests)==2 and cp.commits==0
