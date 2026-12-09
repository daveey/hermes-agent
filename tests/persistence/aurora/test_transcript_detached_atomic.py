"""Whole detached-result public consumers, atomic lineage dedupe and indexes."""
import copy
from contextlib import nullcontext
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import DelegationDelivery
from persistence.core.errors import PersistenceError,TurnLeaseLost
from tests._fixtures.persistence_sqlite.conversation._store import detached_results as original
from tests._fixtures.persistence_sqlite.conversation._store import messages
from persistence.conversation import message_rules as rules
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp=helpers.cp
database=helpers.database
rows=helpers.rows
wire=helpers.wire
PATH=helpers.PATH


def invoke(repo,kind):
    if kind=='completion':return repo.append_completion_note('root','unit','result\x00🌊','note',{'keep':1})
    return repo.append_delegation_delivery('root',DelegationDelivery('result\x00🌊',{'delegation_id':'unit','presentation_suppressed':kind=='hidden','keep':1}))


def setup(conn,kind,placement):
    if placement in ('parent','fork_parent','cycle_parent'):
        conn.execute("UPDATE sessions SET parent_session_id='other' WHERE id='root'")
        conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='other'")
        if placement=='fork_parent':conn.execute('UPDATE sessions SET model_config=? WHERE id=\'root\'',('{"fork":true}',))
        if placement=='cycle_parent':conn.execute("UPDATE sessions SET parent_session_id='root',end_reason='compression' WHERE id='other'")
    if placement!='absent':
        sid='other' if placement in ('parent','fork_parent','cycle_parent','unrelated') else 'root'
        meta='{"completion_admission":"unit"}' if kind=='completion' else '{"delegation_id":"unit"}'
        if placement=='duplicate_json':meta='{"delegation_id":"unit","delegation_id":"wrong","completion_admission":"unit","completion_admission":"wrong"}'
        if placement=='wrong_notice':meta='{"delegation_id":"unit","delivery_notice":"other"}' if kind!='completion' else '{"completion_admission":"wrong"}'
        display='hidden' if placement=='hidden_row' else 'async_delegation_complete'
        if placement=='wrong_kind':display='other'
        conn.execute('UPDATE messages SET display_metadata=?,display_kind=?,session_id=?,active=? WHERE id=1',
                     (meta,display,sid,0 if placement=='inactive' else 1))


def holder(conn):
    return SimpleNamespace(_TRANSCRIPT_WRITE_PATIENCE_S=1.,_execute_write=lambda fn,**kw:fn(conn))


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
@pytest.mark.parametrize('placement',['absent','same','inactive','hidden_row','parent','fork_parent','unrelated','wrong_kind','wrong_notice','duplicate_json'])
def test_detached_results_match_original_transaction(cp,monkeypatch,kind,placement):
    monkeypatch.setattr(rules,'mint_uid',lambda:'prepared-once')
    with monkeypatch.context() as frozen:
        frozen.setattr(time,'time',lambda:44.)
        with database() as conn:
            setup(conn,kind,placement);initial=rows(conn)
            if kind=='completion':expected_id=original.append_completion_note(holder(conn),'root','unit','result\x00🌊','note',{'keep':1})
            else:expected_id=original.append_delegation_delivery(holder(conn),'root','result\x00🌊',{'delegation_id':'unit','presentation_suppressed':kind=='hidden','keep':1})
            expected=rows(conn);seq=conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0]
        cp.sessions,cp.messages=copy.deepcopy(initial)
        try:result=invoke(cp.repo,kind)
        except PersistenceError as exc:result=type(exc).__name__
    assert result==expected_id
    assert (cp.sessions,cp.messages)==expected and cp.sequence==seq


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
@pytest.mark.parametrize('duplicate',[False,True])
def test_dedupe_precedes_live_turn_guard_and_new_result_refuses(cp,kind,duplicate):
    cp.workers['turn_leases']=[dict(conversation_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)]
    if duplicate:
        cp.messages[0]['display_kind']='hidden'
        cp.messages[0]['display_metadata']='{"delegation_id":"unit","completion_admission":"unit"}'
    before=copy.deepcopy(wire(cp))
    if duplicate:assert invoke(cp.repo,kind)==1
    else:
        with pytest.raises(TurnLeaseLost):invoke(cp.repo,kind)
    assert wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
def test_live_compression_lock_does_not_block_detached_append(cp,kind):
    cp.workers['compression_locks']=[dict(session_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)]
    try:result=invoke(cp.repo,kind)
    except PersistenceError as exc:result=type(exc).__name__
    assert result==20
    assert cp.commits==1 and len(cp.workers['compression_locks'])==1


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_outcome_never_rereads_or_replays(cp,kind,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError):invoke(cp.repo,kind)
    assert len([p for p,b in cp.requests if p==PATH+'read'])==1
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==1


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
def test_conflict_retries_same_prepared_identity(cp,kind):
    cp.conflicts=1
    invoke(cp.repo,kind)
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==2 and cp.commits==1
    assert writes[0]['messages']==writes[1]['messages']


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
def test_readonly_refuses_before_io(cp,kind):
    with pytest.raises(PersistenceError):invoke(AuroraMessages(replace(cp.ctx,read_only=True)),kind)
    assert not cp.requests


@pytest.mark.parametrize('kind',['completion','delivery','hidden'])
@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_readiness_owner_refusal(cp,kind,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):invoke(cp.repo,kind)
    assert cp.commits==0


@pytest.mark.parametrize('kind',['missing','null','partial','summary'])
def test_public_display_index_matches_original(cp,kind):
    with database() as conn:
        if kind=='missing':conn.execute("DELETE FROM messages WHERE session_id='root'")
        if kind=='partial':conn.execute('UPDATE messages SET display_identity=x\'aabb\',display_order=99 WHERE id=2')
        if kind=='summary':conn.execute("UPDATE messages SET _compressed_summary=1,message_uid='first' WHERE id=3")
        initial=rows(conn)
        h=SimpleNamespace(_read_ctx=lambda:nullcontext(conn),_read_one=lambda sql,args:conn.execute(sql,args).fetchone(),_execute_write=lambda fn,**kw:fn(conn))
        messages._ensure_display_order(h,'root');expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    try:cp.repo.ensure_display_index('root')
    except PersistenceError:pass
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==19
