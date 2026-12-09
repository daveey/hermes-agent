"""Whole public batch writer, original SQLite oracle and owned HTTP boundary."""
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import NewMessage, RowDisposition
from persistence.core.errors import PersistenceError, TurnLeaseLost
from tests._fixtures.persistence_sqlite.conversation.messages import SQLiteMessageRepository
from persistence.conversation.transcript.repair import transcript_row_snapshot
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp=helpers.cp
loopback_only=helpers.loopback_only


def oracle(messages,chunk_rows=None,setup=None):
    with helpers.database() as conn:
        if setup:setup(conn)
        holder=SimpleNamespace(_execute_write=lambda fn,**kw:fn(conn),_TRANSCRIPT_WRITE_PATIENCE_S=1)
        result=SQLiteMessageRepository(SimpleNamespace(holder=lambda:holder)).append_batch('root',messages,chunk_rows=chunk_rows)
        return helpers.rows(conn),conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0],result


def message(**kw):
    return NewMessage(**(dict(role='assistant',content='new',timestamp=44.,message_uid='fresh')|kw))


@pytest.mark.parametrize('kind',['plain','tools','structured','checkpoint','source-affinity','reasoning-user','empty'])
@pytest.mark.parametrize('chunk_rows',[None,1,2])
def test_batch_complete_transaction_matches_original(cp,kind,chunk_rows):
    groups={
        'plain':[message(),message(role='user',content='tail',timestamp=45.,message_uid='tail')],
        'tools':[message(tool_calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{}'}},),tool_call_uids={'call':'tool-occurrence'}),message(role='tool',content='result',tool_call_id='call',message_uid='result',timestamp=45.)],
        'structured':[message(content=[{'type':'text','text':'🌊'}])],
        'checkpoint':[message(codex_reasoning_items=[{'type':'compaction','encrypted_content':'a'}]),message(message_uid='next',timestamp=45.,codex_reasoning_items=[{'type':'compaction','encrypted_content':'b'}])],
        'source-affinity':[message(platform_message_id=123,token_count=2.,display_metadata={'literal':'json:raw\x00'})],
        'reasoning-user':[message(role='user',reasoning='not retained in batch',reasoning_details=[{'x':1}])],
        'empty':[],
    }
    items=groups[kind];expected,sequence,result=oracle(items,chunk_rows)
    actual=cp.repo.append_batch('root',items,chunk_rows=chunk_rows)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and actual==result
    expected_commits=0 if not items else ((len(items)+chunk_rows-1)//chunk_rows if chunk_rows else 1)
    assert cp.commits==expected_commits


@pytest.mark.parametrize('kind',['owned-rewrite','stale-snapshot','logical-cas','legacy-user','legacy-blank','legacy-filled','restored','restored-edit','fresh-copied-uid','wrong-role','missing-target','inactive'])
def test_repair_adoption_and_restored_uid_contract(cp,kind):
    def setup(conn):
        if kind in ('legacy-blank','legacy-filled'):
            conn.execute("UPDATE messages SET role='assistant',content=? WHERE id=1",('' if kind=='legacy-blank' else 'winner',))
        if kind=='owned-rewrite':
            conn.execute("UPDATE messages SET display_metadata=? WHERE id=1",('{"reactions":[{"emoji":"ok"}],"typed_ask":{"x":1}}',))
    with helpers.database() as conn:
        setup(conn);sessions,rows=helpers.rows(conn)
    cp.sessions[:]=sessions;cp.messages[:]=rows
    row=rows[0];snapshot=transcript_row_snapshot(row)
    variants={
        'owned-rewrite':message(role='user',content='edited',repair_target=1,db_row_snapshot=snapshot,message_uid='caller-cannot-rebind'),
        'stale-snapshot':message(role='user',content='loser',repair_target=1,db_row_snapshot='stale'),
        'logical-cas':message(role='user',content='logical edit',db_row_snapshot=snapshot,message_uid='first'),
        'legacy-user':message(role='user',content='legacy never replaces user',repair_target=1),
        'legacy-blank':message(content='repaired blank',repair_target=1),
        'legacy-filled':message(content='must adopt content only',repair_target=1,reasoning='live sanitizer'),
        'restored':message(role='user',content='kept',message_uid='first',restored_from_store=True),
        'restored-edit':message(role='user',content='changed',message_uid='first',restored_from_store=True),
        'fresh-copied-uid':message(role='user',content='kept',message_uid='first'),
        'wrong-role':message(content='not user',repair_target=1),
        'missing-target':message(repair_target=777),
        'inactive':message(role='user',content='archive edit',repair_target=3,db_row_snapshot=transcript_row_snapshot(rows[2])),
    }
    items=[variants[kind]];expected,sequence,result=oracle(items,setup=setup)
    actual=cp.repo.append_batch('root',items)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and actual==result
    assert actual.outcomes[0].message_uid==result.outcomes[0].message_uid


@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_batch_readiness_fail_closed_and_progress_has_no_false_commits(cp,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError) as caught:cp.repo.append_batch('root',[message()])
    assert cp.commits==0
    assert caught.value.batch_progress.outcomes==()
    assert caught.value.batch_progress.uids[0].message_uid=='fresh'


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'bad'),(409,{'detail':{'reason':'stale_epoch'}})])
def test_batch_unknown_outcome_is_not_replayed_or_advertised_as_committed(cp,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError) as caught:cp.repo.append_batch('root',[message(),message(message_uid='second')])
    assert cp.commits==1
    assert len([p for p,b in cp.requests if p==helpers.PATH+'replace'])==1
    assert caught.value.batch_progress.outcomes==()
    assert [r.message_uid for r in caught.value.batch_progress.uids]==['fresh','second']


def test_batch_chunk_progress_keeps_only_acknowledged_chunks(cp):
    request=cp.ctx.transport.request
    def fail_second(*args,**kwargs):
        if cp.commits==1:cp.reply=(0,{})
        return request(*args,**kwargs)
    cp.ctx.transport.request=fail_second
    with pytest.raises(PersistenceError) as caught:
        cp.repo.append_batch('root',[message(),message(message_uid='second')],chunk_rows=1)
    assert cp.commits==2
    assert [int(r.id) for r in caught.value.batch_progress.outcomes]==[20]
    assert [r.message_uid for r in caught.value.batch_progress.uids]==['fresh','second']
    assert caught.value.batch_progress.outcomes[0].disposition is RowDisposition.APPENDED


def test_batch_conflict_recomputes_without_duplicate_output(cp):
    cp.conflicts=1
    result=cp.repo.append_batch('root',[message()])
    assert cp.commits==1 and cp.sequence==20
    assert [int(r.id) for r in result.outcomes]==[20]
    assert len([p for p,b in cp.requests if p==helpers.PATH+'replace'])==2


def test_batch_readonly_and_empty_are_side_effect_free(cp):
    with pytest.raises(PersistenceError):AuroraMessages(replace(cp.ctx,read_only=True)).append_batch('root',[])
    assert not cp.requests
    assert cp.repo.append_batch('missing',[]).outcomes==() and not cp.requests


@pytest.mark.parametrize('native',[False,True])
def test_batch_lease_guard_refuses_whole_chunk(cp,native):
    lease=dict(conversation_id='root',holder='foreign',acquired_at=1.,expires_at=1e20)
    if native:cp.native_lease=lease|dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    before=copy.deepcopy(helpers.wire(cp))
    with pytest.raises(TurnLeaseLost) as caught:cp.repo.append_batch('root',[message(),message(message_uid='second')],turn_lease_holder='mine')
    assert cp.commits==0 and helpers.wire(cp)==before
    assert caught.value.batch_progress.outcomes==()


@pytest.mark.parametrize('clones',[0,1,2])
def test_inactive_row_resolves_only_one_payload_identical_active_clone(cp,clones):
    def setup(conn):
        conn.execute("UPDATE messages SET active=0 WHERE id=1")
        conn.execute("UPDATE messages SET display_identity='identity',display_order=1 WHERE id=1")
        columns=[r[1] for r in conn.execute('PRAGMA table_info(messages)') if r[1]!='id']
        for index in range(clones):
            conn.execute('INSERT INTO messages('+','.join(columns)+') SELECT '+','.join(columns)+' FROM messages WHERE id=1')
            conn.execute('UPDATE messages SET active=1 WHERE id=?',(20+index,))
    with helpers.database() as conn:
        setup(conn);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
        cp.sequence=conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0]
    item=message(role='user',content='owned edit',repair_target=1,db_row_snapshot=transcript_row_snapshot(cp.messages[0]))
    expected,sequence,result=oracle([item],setup=setup)
    actual=cp.repo.append_batch('root',[item])
    assert actual==result and (cp.sessions,cp.messages)==expected and cp.sequence==sequence
    assert int(actual.outcomes[0].id)==(20 if clones==1 else 1)


@pytest.mark.parametrize('metadata',[
    '{ "typed_ask" : {"kind":"old"}, "literal":1.000,"typed_ask":{"kind":"duplicate"} }',
    '{"typed_ask":null,"literal":1}', '{"typed_ask":false,"literal":1}',
    'not valid json', '[1,2]', None,
])
def test_owned_rewrite_preserves_metadata_lens_and_display_peers(cp,metadata):
    def setup(conn):
        conn.execute("UPDATE messages SET display_identity='old',display_order=1 WHERE id IN (1,2)")
        conn.execute('UPDATE messages SET display_metadata=? WHERE id=1',(metadata,))
    with helpers.database() as conn:
        setup(conn);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
    item=message(role='user',content='modified',repair_target=1,db_row_snapshot=transcript_row_snapshot(cp.messages[0]))
    expected,sequence,result=oracle([item],setup=setup)
    actual=cp.repo.append_batch('root',[item])
    assert (cp.sessions,cp.messages)==expected and actual==result and cp.sequence==sequence


@pytest.mark.parametrize('chunk_rows',[None,1])
def test_unknown_write_retains_prepared_uids_but_never_unacknowledged_row_stamps(cp,chunk_rows):
    cp.reply=(0,{})
    with pytest.raises(PersistenceError) as caught:
        cp.repo.append_batch('root',[message(message_uid=None)],chunk_rows=chunk_rows)
    progress=caught.value.batch_progress
    assert progress.outcomes==() and cp.commits==1
    stored=next(r for r in cp.messages if r['id']==20)
    assert progress.uids[0].message_uid==stored['message_uid']
    assert progress.uids[0].message_uid


@pytest.mark.parametrize('chunk_rows',[None,1])
def test_prepared_tool_identity_pairs_across_chunk_boundary(cp,chunk_rows):
    items=[message(message_uid=None,tool_calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{}'}},)),
           message(role='tool',content='result',message_uid=None,tool_call_id='call')]
    result=cp.repo.append_batch('root',items,chunk_rows=chunk_rows)
    a,b=result.outcomes
    assert a.tool_call_uids and a.tool_call_uids['call']==b.tool_call_uid
    assert a.message_uid and b.message_uid and a.message_uid!=b.message_uid


@pytest.mark.parametrize('native',[False,True])
def test_expired_holder_renewal_and_whole_batch_share_publication(cp,native):
    lease=dict(conversation_id='root',holder='mine',acquired_at=1.,expires_at=2.)
    if native:cp.native_lease=lease|dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    cp.repo.append_batch('root',[message(),message(message_uid='second')],turn_lease_holder='mine')
    renewed=cp.native_lease if native else cp.workers['turn_leases'][0]
    assert renewed['expires_at']>2. and cp.commits==1 and cp.sequence==21
    assert cp.revisions['workers']==5+int(not native)


@pytest.mark.parametrize('field',['message_count','tool_call_count','transcript_revision'])
@pytest.mark.parametrize('value',[None,b'12suffix',b'\xff1','12suffix','opaque',2.5,-7,2**63-1,float('inf')])
def test_original_counter_arithmetic_keeps_sqlite_storage_semantics(cp,field,value):
    if field=='transcript_revision' and value is None:
        import sqlite3
        with helpers.database() as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE sessions SET transcript_revision=NULL')
        assert cp.commits==0
        return
    def setup(conn):conn.execute('UPDATE sessions SET '+field+'=? WHERE id=\'root\'',(value,))
    with helpers.database() as conn:
        setup(conn);cp.sessions[:],cp.messages[:]=helpers.rows(conn)
    if field=='transcript_revision':
        items=[message(role='user',content='rewrite',repair_target=1,db_row_snapshot=transcript_row_snapshot(cp.messages[0]))]
    else:items=[message(tool_calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{}'}},),tool_call_uids={'call':'uid'})]
    expected,sequence,result=oracle(items,setup=setup)
    actual=cp.repo.append_batch('root',items)
    assert (cp.sessions,cp.messages)==expected and cp.sequence==sequence and actual==result
