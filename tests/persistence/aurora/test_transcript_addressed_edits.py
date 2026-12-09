"""Whole public addressed-row consumers against original SQLite operations."""
import copy
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store import messages as original
from tests._fixtures.persistence_sqlite.conversation._store import api_content
from tests.persistence.aurora import test_transcript_replace_physical as helpers

base_cp=helpers.cp
database=helpers.database


@pytest.fixture
def cp(base_cp):
    with database() as conn:
        arrange(conn,'normal')
        base_cp.sessions,base_cp.messages=rows(conn)
    return base_cp

rows=helpers.rows
wire=helpers.wire
PATH=helpers.PATH


def holder(conn):
    return SimpleNamespace(_write_rowcount=lambda sql,args:conn.execute(sql,args).rowcount,
        _execute_write=lambda fn:fn(conn),_read_one=lambda sql,args:conn.execute(sql,args).fetchone(),
        _read_all=lambda sql,args:conn.execute(sql,args).fetchall(),_read_ctx=lambda:nullcontext(conn))


def call(repo,verb,kind):
    rid=2
    content={'parts':['🌊','\x00']} if kind=='parts' else ' rewritten\ud800 '
    metadata=None if kind=='no_meta' else {'drop':None,'nested':{'gone':None,'new':'🌊'},'new':2}
    if verb=='set_user_message_content':return repo.set_user_message_content('root',rid,content,metadata)
    if verb=='deactivate_message':return repo.deactivate_message('root',rid)
    if verb=='deactivate_messages_by_display_kind':return repo.deactivate_messages_by_display_kind('root','pivot')
    if verb=='set_latest_matching_message_display_kind':
        return repo.set_latest_matching_message_display_kind('root',role='user',content='dropped',display_kind='new\ud800',display_metadata=metadata)
    if verb=='set_message_api_content':return repo.set_message_api_content('root',rid,'dropped','api\x00🌊\ud800')
    if verb=='set_latest_user_api_content':return repo.set_latest_user_api_content('root','dropped','api\x00🌊\ud800')
    raise AssertionError(verb)


VERBS=['set_user_message_content','deactivate_message','deactivate_messages_by_display_kind',
       'set_latest_matching_message_display_kind','set_message_api_content','set_latest_user_api_content']


def arrange(conn,kind):
    conn.execute("UPDATE messages SET display_kind='pivot',api_content='old',display_metadata=? WHERE id=2",
        ('{ "drop":1,"nested":{"keep":1,"gone":3},"reactions":[{"emoji":"👍"}],"n":1e+09,"escaped":"\\u0061" }',))
    edits={
        'inactive':"UPDATE messages SET active=0 WHERE id=2",
        'compacted':"UPDATE messages SET active=0,compacted=1 WHERE id=2",
        'wrong_role':"UPDATE messages SET role='assistant' WHERE id=2",
        'wrong_session':"UPDATE messages SET session_id='other' WHERE id=2",
        'missing':"DELETE FROM messages WHERE id=2",
        'duplicate':"INSERT INTO messages(id,session_id,role,content,timestamp,display_kind) VALUES(8,'root','user','dropped',99.,'pivot')",
        'peer':"UPDATE messages SET display_identity=(SELECT display_identity FROM messages WHERE id=2),display_order=2 WHERE id=3",
        'invalid_meta':"UPDATE messages SET display_metadata='bad' WHERE id=2",
        'duplicate_meta':'''UPDATE messages SET display_metadata='{"drop":1,"drop":2,"nested":{"gone":3,"gone":4,"keep":7}}' WHERE id=2''',
        'scalar_meta':"UPDATE messages SET display_metadata='[1,2]' WHERE id=2",
        'null_content':"UPDATE messages SET content=NULL WHERE id=2",
    }
    # Materialize the same original display indexes before the edit trigger.
    original._ensure_display_order(holder(conn),'root')
    if kind in edits:conn.execute(edits[kind])


class Oracle:
    def __init__(self,conn):self.conn=conn
    def __getattr__(self,name):
        fn=getattr(api_content if 'api_content' in name else original,name)
        def invoke(*a,**kw):return fn(holder(self.conn),*a,**kw)
        return invoke


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('kind',['normal','no_meta','parts','inactive','compacted','wrong_role','wrong_session','missing','duplicate','peer','invalid_meta','duplicate_meta','scalar_meta','null_content'])
def test_public_edits_match_original_all_cells_and_clocks(cp,verb,kind):
    with database() as conn:
        arrange(conn,kind);initial=rows(conn)
        expected_result=call(Oracle(conn),verb,kind);expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    try:result=call(cp.repo,verb,kind)
    except PersistenceError as exc:result=type(exc).__name__
    assert result==bool(expected_result) if verb!='deactivate_messages_by_display_kind' else result==expected_result
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==19
    assert not any(p for p,b in cp.requests if not p.startswith('/v1/coordination/'))


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_write_outcome_no_reread_or_replay(cp,verb,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError):call(cp.repo,verb,'normal')
    assert len([p for p,b in cp.requests if p==PATH+'read'])==1
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==1


@pytest.mark.parametrize('verb',VERBS)
def test_conflict_recomputes_only_proven_conflict(cp,verb):
    cp.conflicts=1
    call(cp.repo,verb,'normal')
    assert cp.commits==1
    assert len([p for p,b in cp.requests if p==PATH+'read'])==2


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_owner_readiness_no_fallback(cp,verb,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):call(cp.repo,verb,'normal')
    assert cp.commits==0 and not [p for p,b in cp.requests if p==PATH+'replace']


@pytest.mark.parametrize('verb',VERBS)
def test_readonly_refuses_before_io(cp,verb):
    with pytest.raises(PersistenceError):call(AuroraMessages(replace(cp.ctx,read_only=True)),verb,'normal')
    assert not cp.requests


@pytest.mark.parametrize('kind',['active','clone','ambiguous','older','different_time','different_content','different_role','wrong_session','missing','null'])
def test_active_clone_resolution_original_cut_on_readonly_handle(cp,kind):
    with database() as conn:
        if kind!='active':conn.execute('UPDATE messages SET active=0 WHERE id=2')
        if kind in ('clone','ambiguous','different_time','different_content','different_role','null'):
            conn.execute("INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(8,'root','user','dropped',42.)")
        changes={
            'ambiguous':"INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(9,'root','user','dropped',42.)",
            'different_time':'UPDATE messages SET timestamp=43 WHERE id=8',
            'different_content':"UPDATE messages SET content='other' WHERE id=8",
            'different_role':"UPDATE messages SET role='assistant' WHERE id=8",
            'wrong_session':"UPDATE messages SET session_id='other' WHERE id=2",
            'missing':'DELETE FROM messages WHERE id=2',
            'null':'UPDATE messages SET content=NULL WHERE id IN (2,8)',
        }
        if kind in changes:conn.execute(changes[kind])
        expected=original.resolve_active_row_id(holder(conn),'root',2)
        cp.sessions,cp.messages=rows(conn)
    before=copy.deepcopy(wire(cp))
    try:result=AuroraMessages(replace(cp.ctx,read_only=True)).resolve_active_row_id('root',2)
    except PersistenceError as exc:result=type(exc).__name__
    assert result==expected
    assert wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('raw',[
    '{ "keep" : 1e+09, "escaped":"\\\\u0061", "drop":1,"drop":2 }',
    '{"nested":{"gone":1,"gone":2,"keep":1},"\\\\u006eew":7}',
    b'{"keep":1,"drop":1}', b'not-json',
    '{"null\\\\u0000key":1,"other":3}', 'NaN', '{unquoted:1}',
    None,'[]','7','null', '{"keep":'+('['*500)+'1'+(']'*500)+'}',
])
@pytest.mark.parametrize('patch',[
    {},{'drop':None,'new':2,'nested':{'gone':None}},
    {'keep':float('inf'),'new':float('nan')}, {'null\x00key':None,'other':4},
    {'new':{'gone':None,'nested':{'keep':3}}},
])
def test_public_metadata_patch_preserves_json1_tokens_duplicates_and_null(cp,raw,patch):
    with database() as conn:
        conn.execute('UPDATE messages SET display_metadata=? WHERE id=2',(raw,))
        initial=rows(conn)
        expected_result=original.set_user_message_content(holder(conn),'root',2,'dropped',patch)
        expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    try:result=cp.repo.set_user_message_content('root',2,'dropped',patch)
    except PersistenceError as exc:result=type(exc).__name__
    assert result==bool(expected_result)
    assert (cp.sessions,cp.messages)==expected


@pytest.mark.parametrize('verb',['set_user_message_content','deactivate_message','set_message_api_content'])
@pytest.mark.parametrize('rid',[True,False,None,0,-1,'2',2.0])
def test_invalid_address_does_not_open_or_mutate(cp,verb,rid):
    fn=getattr(cp.repo,verb)
    args=('root',rid)
    if verb=='set_user_message_content':args+=('new',)
    if verb=='set_message_api_content':args+=('dropped','api')
    assert fn(*args) is False
    assert not cp.requests

