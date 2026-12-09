"""Whole public prune consumers, original transaction oracle and SQLite veto."""
import copy
from dataclasses import replace
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import HeldMessage, NewMessage, PrunedRowChange
from persistence.core.errors import PersistenceError, PruneRowStale, PruneRowUnresolved, TurnLeaseLost

from tests._fixtures.persistence_sqlite.conversation._store import prune_rewrite as original
from tests._fixtures.persistence_sqlite.conversation._store.messages import _ensure_display_order
from persistence.conversation.transcript.repair import transcript_row_snapshot
from tests.persistence.aurora import test_transcript_replace_physical as helpers
from persistence.conversation.transcript import records as public

cp=helpers.cp
database=helpers.database
rows=helpers.rows
wire=helpers.wire
PATH=helpers.PATH


def setup(conn):
    conn.execute("UPDATE messages SET role='assistant',content='answer',tool_calls=?,message_uid='assistant',reasoning='reason' WHERE id=1",
        ('[{"id":"call","type":"function","function":{"name":"x","arguments":"{}"}}]',))
    conn.execute("UPDATE messages SET role='tool',content='result',tool_call_id='call',message_uid='tool' WHERE id=2")
    conn.execute("UPDATE sessions SET model_config=? WHERE id='root'",('{"keep":1,"drop":2}',))
    holder=SimpleNamespace(_execute_write=lambda fn:fn(conn),_read_retrying_ioerr=lambda fn:fn(conn),
        _read_ctx=lambda:nullcontext(conn),_read_one=lambda sql,args:conn.execute(sql,args).fetchone())
    _ensure_display_order(holder,'root')
    return holder


def change(kind='content',address='row',snapshot=False):
    before=NewMessage('tool','result',tool_call_id='call',message_uid='tool')
    fields={
        'content':dict(content='pruned'), 'api':dict(api_content='api\x00🌊'),
        'metadata':dict(display_metadata={'raw':'\x00🌊','reaction':[1]}),
        'reasoning':dict(reasoning='new'), 'token':dict(token_count=91),
        'tool_name':dict(tool_name='new'), 'role':dict(role='assistant'),
        'identity':dict(message_uid='new-uid',tool_call_uid='stable'),
        'unchanged':{}, 'null':dict(content=None),
        'parts':dict(content=[{'type':'text','text':'pruned'}]),
        'display':dict(display_kind='stub'), 'observed':dict(observed=True),
        'compressed':dict(compressed_summary=True), 'effect':dict(effect_disposition='observed'),
        'platform':dict(platform_message_id='platform'),
    }[kind]
    held=HeldMessage('tool','result',row_id=2 if address=='row' else None,
        tool_call_id='call' if address!='content' else None,persisted=True,message_uid='tool')
    if snapshot:
        with database() as conn:
            setup(conn);row=dict(conn.execute('SELECT * FROM messages WHERE id=2').fetchone())
        held=replace(held,db_row_snapshot=transcript_row_snapshot(row))
    return PrunedRowChange(original=held,before=before,replacement=replace(before,**fields))


def oracle(changes,patch=None):
    with database() as conn:
        holder=setup(conn);initial=rows(conn)
        pairs=[(public._pruned_original(c),public._message_dict(c.replacement)) for c in changes]
        for _,replacement in pairs:replacement.pop('_db_row_snapshot',None)
        count=original.rewrite_pruned_rows(holder,'root',pairs,model_config_patch=patch)
        return initial,rows(conn),conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0],count,tuple(p.get('_db_row_snapshot') for _,p in pairs)


def initialize(cp):
    with database() as conn:
        setup(conn);cp.sessions,cp.messages=rows(conn)


@pytest.mark.parametrize('kind',['content','api','metadata','reasoning','token','identity','unchanged','null','parts','display','tool_name','observed','compressed','effect','platform'])
@pytest.mark.parametrize('address',['row','tool'])
def test_prune_matches_all_original_cells_sequence_slots_and_snapshots(cp,kind,address):
    changes=[change(kind,address,snapshot=True)]
    initial,expected,sequence,count,snapshots=oracle(changes,{'drop':None,'atomic':'\x00🌊'})
    cp.sessions,cp.messages=copy.deepcopy(initial)
    result=cp.repo.rewrite_pruned_rows('root',changes,model_config_patch={'drop':None,'atomic':'\x00🌊'})
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.rewritten==count and result.snapshots==snapshots
    assert cp.commits==1
    assert [p for p,b in cp.requests if p==PATH+'replace']==[PATH+'replace']


@pytest.mark.parametrize('kind',['empty','unchanged','config_only'])
def test_noop_and_config_only(cp,kind):
    initialize(cp)
    changes=[change('unchanged')] if kind=='unchanged' else []
    patch={'drop':None} if kind=='config_only' else None
    before=copy.deepcopy(wire(cp))
    result=cp.repo.rewrite_pruned_rows('root',changes,model_config_patch=patch)
    assert result.rewritten==0 and result.snapshots==tuple(None for _ in changes)
    assert cp.commits==int(kind=='config_only')
    if kind!='config_only':assert wire(cp)==before


@pytest.mark.parametrize('kind',['stale_digest','stale_body','wrong_role','inactive','missing','merged','user','role_change','ambiguous'])
def test_refusal_rolls_back_whole_plan_and_config(cp,kind):
    initialize(cp);c=change()
    held_changes={'stale_digest':{'db_row_snapshot':'stale'},'stale_body':{'content':'stale'},
                  'merged':{'absorbed_row_ids':(1,)},'user':{'role':'user'},'ambiguous':{'row_id':None}}
    if kind in held_changes:c=replace(c,original=replace(c.original,**held_changes[kind]))
    if kind=='role_change':c=change('role')
    row_changes={'wrong_role':{'role':'assistant'},'inactive':{'active':0}}
    if kind in row_changes:cp.messages[1].update(row_changes[kind])
    if kind=='missing':cp.messages[:]=[r for r in cp.messages if r['id']!=2]
    if kind=='ambiguous':
        twin=copy.deepcopy(cp.messages[1]);twin['id']=8;cp.messages.append(twin);cp.messages.sort(key=lambda r:r['id'])
    before=copy.deepcopy(wire(cp))
    expected=PruneRowStale if kind in ('stale_digest','stale_body','wrong_role','inactive','missing') else PruneRowUnresolved
    with pytest.raises(expected):cp.repo.rewrite_pruned_rows('root',[change('api'),c],model_config_patch={'must_not_land':True})
    assert wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_committed_outcome_is_never_replayed(cp,status,payload):
    initialize(cp);cp.reply=status,payload
    with pytest.raises(PersistenceError):cp.repo.rewrite_pruned_rows('root',[change()])
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==1
    assert len([p for p,b in cp.requests if p==PATH+'read'])==1


def test_only_proven_conflict_recomputes(cp):
    initialize(cp);cp.conflicts=1
    result=cp.repo.rewrite_pruned_rows('root',[change()])
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==2 and cp.commits==1 and result.rewritten==1
    assert writes[0]['messages']==writes[1]['messages']


@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_read_refusal_has_no_local_fallback(cp,reason):
    initialize(cp);cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):cp.repo.rewrite_pruned_rows('root',[change()])
    assert cp.commits==0


def test_readonly_refuses_before_io(cp):
    with pytest.raises(PersistenceError):AuroraMessages(replace(cp.ctx,read_only=True)).rewrite_pruned_rows('root',[change()])
    assert not cp.requests


@pytest.mark.parametrize('native',[False,True])
def test_turn_holder_and_renewal_join_config_and_rows(cp,native):
    initialize(cp)
    lease=dict(conversation_id='root',holder='holder',acquired_at=1.,expires_at=1.)
    if native:cp.native_lease=lease|dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    with pytest.raises(TurnLeaseLost):cp.repo.rewrite_pruned_rows('root',[change()],turn_lease_holder='wrong')
    assert cp.commits==0
    result=cp.repo.rewrite_pruned_rows('root',[change()],turn_lease_holder='holder',model_config_patch={'joined':True})
    assert result.rewritten==1 and cp.commits==1
    assert (cp.native_lease if native else cp.workers['turn_leases'][0])['expires_at']>1


@pytest.mark.parametrize('address',['row','uid'])
@pytest.mark.parametrize('kind',['same','body','digest','inactive','absent','unpersisted','system','duplicate'])
def test_held_rewrite_detection_matches_original_read_only(cp,address,kind):
    with database() as conn:
        holder=setup(conn);row=dict(conn.execute('SELECT * FROM messages WHERE id=2').fetchone())
        held=HeldMessage('tool','result',row_id=2 if address=='row' else None,persisted=True,
            message_uid='tool',tool_call_id='call',db_row_snapshot=transcript_row_snapshot(row))
        edits={'body':"UPDATE messages SET content='new' WHERE id=2",
               'digest':"UPDATE messages SET tool_name='new' WHERE id=2",
               'inactive':'UPDATE messages SET active=0 WHERE id=2',
               'absent':'DELETE FROM messages WHERE id=2',
               'duplicate':"INSERT INTO messages(session_id,role,content,timestamp,message_uid,tool_call_id) VALUES('root','tool','newest',43.,'tool','call')"}
        if kind in edits:conn.execute(edits[kind])
        held_edits={'unpersisted':{'persisted':False},'system':{'role':'system'}}
        if kind in held_edits:held=replace(held,**held_edits[kind])
        expected=original.rewritten_held_row_ids(holder,'root',[public._held_dict(held)])
        cp.sessions,cp.messages=rows(conn)
        cp.sequence=conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0]
    before=copy.deepcopy(wire(cp))
    result=AuroraMessages(replace(cp.ctx,read_only=True)).rewritten_held_row_ids('root',[held])
    assert result==tuple(expected)
    assert wire(cp)==before and cp.commits==0
