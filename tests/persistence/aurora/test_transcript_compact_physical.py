"""Physical compact oracle and public-consumer acceptance, no runtime SQLite.

The public cases intentionally require the owner-injected production dispatch;
the reducer cases exercise the detached implementation before that wiring lands.
The HTTP fakeplan is not a substitute for CP model_config authorization tests.
"""
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import NewMessage, HeldMessage, HeldCoverage, Watermark
from persistence.core.errors import CompressionInProgress, HeldRowRewritten, PersistenceError
from persistence.conversation.transcript.records import _held_dict, _message_dict, _stamp
from tests._fixtures.persistence_sqlite.conversation._store.messages import archive_and_compact
from persistence.conversation.transcript.repair import transcript_row_snapshot
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp=helpers.cp
database=helpers.database
rows=helpers.rows
wire=helpers.wire
PATH=helpers.PATH


@pytest.fixture
def call(cp):
    return lambda replacement,**kw:cp.repo.compact('root',replacement,**kw)


def oracle(replacement,kwargs,setup=None):
    with database() as conn:
        if setup:setup(conn)
        before=rows(conn)
        initial_sequence=conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0]
        items=[_message_dict(m) for m in replacement]
        holder=SimpleNamespace(_execute_write=lambda fn:fn(conn))
        coverage=kwargs.get('coverage');mark=kwargs.get('watermark')
        active=archive_and_compact(holder,'root',items,
            model_config_patch=kwargs.get('model_config_patch'),
            watermark=None if mark is None else int(mark.last_active or 0),
            lock_holder=kwargs.get('lock_holder'),tail_count=kwargs.get('carried_tail_count',0),
            carried_messages=[_held_dict(m) for m in kwargs.get('carried',())] or None,
            covered_ids=None if coverage is None else [int(i) for i in coverage.covered_ids],
            unresolved_held=None if coverage is None else [_held_dict(m) for m in coverage.unresolved],
            held_for_cas=None if kwargs.get('held_for_cas') is None else [_held_dict(m) for m in kwargs['held_for_cas']])
        return (before,initial_sequence),rows(conn),conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()[0],active,items


def setup_complex(conn):
    conn.execute("UPDATE sessions SET model_config=? WHERE id='root'",('{"_branched_from":"origin","keep":1,"drop":2}',))
    conn.execute("UPDATE messages SET api_content=?,display_metadata=?,reasoning=?,reasoning_content=?,reasoning_details=?,codex_reasoning_items=?,codex_message_items=?,token_count=?,platform_message_id=?,finish_reason=?,absorbed_message_uids=? WHERE id=2",
        ('raw\x00api','{"reactions":{"heart":2},"raw":"é"}','reason','raw reasoning','[{"type":"opaque"}]','[{"type":"compaction","encrypted_content":"old"}]','[{"id":"opaque"}]',99,'provider-id','stop','["absorbed"]'))
    conn.execute("UPDATE messages SET display_identity=? WHERE id=3",(b'legacy-identity',))


def setup_merged(conn):
    conn.execute("UPDATE messages SET content='kept\n\ndropped' WHERE id=1")
    conn.execute("UPDATE messages SET content='final' WHERE id=2")
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp,message_uid) VALUES('root','user','third',43.,'third-active')")
    conn.execute("UPDATE sessions SET message_count=3 WHERE id='root'")


summary=NewMessage(role='assistant',content='summary',message_uid='summary',timestamp=50.)
carry_first=NewMessage(role='user',content='kept',message_uid='first',timestamp=42.)
carry_second=NewMessage(role='user',content='dropped',message_uid='second',timestamp=42.)


CASES={
    'all':([summary],{},None),
    'empty':([],{},None),
    'watermark':([summary],{'watermark':Watermark(1)},None),
    'zero_watermark':([summary],{'watermark':Watermark(None)},None),
    'newer_watermark':([summary],{'watermark':Watermark(100)},None),
    'empty_preserves_tail':([] ,{'watermark':Watermark(1)},None),
    'carried_suffix':([summary,carry_second],{'carried_tail_count':1},None),
    'all_carried':([carry_first,carry_second],{'carried_tail_count':2},None),
    'watermark_carried':([summary,carry_second],{'watermark':Watermark(1),'carried_tail_count':1},None),
    'named_carry':([carry_first,summary],{'carried':(HeldMessage('user','kept',row_id=1),)},None),
    'timestamp_carry':([carry_first,summary],{'carried':(HeldMessage('user','kept',timestamp=42.),)},None),
    'timestamp_missing':([carry_first,summary],{'carried':(HeldMessage('user','kept'),)},None),
    'coverage_gap':([summary],{'coverage':HeldCoverage(covered_ids=(2,))},None),
    'coverage_empty':([summary],{'coverage':HeldCoverage()},None),
    'coverage_carry':([summary,carry_first],{'coverage':HeldCoverage(covered_ids=(2,)),'carried':(HeldMessage('user','kept',row_id=1),)},None),
    'coverage_unresolved':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','kept',persisted=True),))},None),
    'coverage_unpersisted':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','never stored'),))},None),
    'coverage_fallback':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','not named',persisted=True),)),'watermark':Watermark(1)},None),
    'coverage_tail':([summary,carry_first],{'coverage':HeldCoverage(covered_ids=(1,)),'carried_tail_count':1},None),
    'retired_coverage':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','kept',retired_row=True),))},None),
    'retired_miss':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','missing',retired_row=True),)),'watermark':Watermark(1)},None),
    'merged_coverage':([summary],{'coverage':HeldCoverage(unresolved=(HeldMessage('user','kept\n\ndropped',merged_durable_rows=2,persisted=True),))},None),
    'model_patch':([summary],{'model_config_patch':{'drop':None,'compression_count':3}},setup_complex),
    'model_clear':([summary],{'model_config_patch':{'_branched_from':None,'keep':None,'drop':None}},setup_complex),
    'model_empty_patch':([summary],{'model_config_patch':{}},setup_complex),
    'raw_tail':([summary],{'watermark':Watermark(1)},setup_complex),
    'archive_identity_reconcile':([summary],{},setup_complex),
    'content_parts':([NewMessage(role='user',content=[{'type':'text','text':'parts'}],message_uid='parts',timestamp=50.)],{},None),
    'tools':([NewMessage(role='assistant',content='call',tool_calls=({'id':'tool','type':'function','function':{'name':'x','arguments':'{}'}},),tool_call_uids={'tool':'tool-uid'},message_uid='call',timestamp=50.),NewMessage(role='tool',content='result',tool_call_id='tool',tool_call_uid='tool-uid',message_uid='result',timestamp=51.)],{},None),
    'checkpoint':([NewMessage(role='assistant',content='old',codex_reasoning_items=[{'type':'compaction','encrypted_content':'old'}],message_uid='old-checkpoint',timestamp=50.),NewMessage(role='assistant',content='new',codex_reasoning_items=[{'type':'compaction','encrypted_content':'new'}],message_uid='new-checkpoint',timestamp=51.)],{},None),
}


@pytest.mark.parametrize('kind',list(CASES))
def test_compact_complete_original_rows_and_stamps(cp,call,kind):
    replacement,kwargs,setup=CASES[kind]
    before,expected,sequence,active,items=oracle(replacement,kwargs,setup)
    cp.sessions,cp.messages=copy.deepcopy(before[0]);cp.sequence=before[1]
    result=call(replacement,**kwargs)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.active_count==active
    assert result.rows==tuple(_stamp(m,{}) for m in items)
    assert cp.commits==1
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==1 and writes[0]['expected_revisions']==dict(metadata=2,authority=3,ledger=4,workers=5)
    assert len(writes[0]['expected_cut'])==64


@pytest.mark.parametrize('lock',['missing','wrong','expired','live'])
def test_lock_guard_is_atomic_and_does_not_renew(cp,call,lock):
    if lock!='missing':
        cp.workers['compression_locks']=[dict(session_id='root',holder='other' if lock=='wrong' else 'holder',acquired_at=1.,expires_at=1. if lock=='expired' else 1e20)]
    before=copy.deepcopy(wire(cp))
    if lock=='live':
        call([summary],lock_holder='holder')
        assert cp.workers==before['workers']
    else:
        with pytest.raises(CompressionInProgress):call([summary],lock_holder='holder')
        assert wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('address',['row','uid'])
@pytest.mark.parametrize('snapshot',[False,True])
def test_held_rewrite_cas_refuses_before_any_mutation(cp,call,address,snapshot):
    if address=='uid' and not snapshot:pytest.skip('UID-only CAS requires a stored-row snapshot by contract')
    held=HeldMessage('user','old body',row_id=1 if address=='row' else None,persisted=True,message_uid='first',
        db_row_snapshot='stale' if snapshot else None)
    before=copy.deepcopy(wire(cp))
    with pytest.raises(HeldRowRewritten):call([summary],held_for_cas=[held],model_config_patch={'must_not_land':True})
    assert wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('address',['row','uid'])
def test_matching_held_snapshot_is_accepted(cp,call,address):
    row=cp.messages[0]
    held=HeldMessage('user','kept',row_id=1 if address=='row' else None,persisted=True,message_uid='first',db_row_snapshot=transcript_row_snapshot(row))
    call([summary],held_for_cas=[held])
    assert cp.commits==1


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'not-json'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_publication_is_never_replayed(cp,call,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError):call([summary])
    assert len([p for p,b in cp.requests if p==PATH+'replace'])==1


def test_only_proven_conflict_recomputes(cp,call):
    cp.conflicts=1
    result=call([replace(summary,message_uid=None)])
    writes=[b for p,b in cp.requests if p==PATH+'replace']
    assert len(writes)==2 and cp.commits==1
    assert writes[0]['messages']==writes[1]['messages']
    assert result.rows[0].message_uid
    assert writes[1]['expected_revisions']['authority']==4


def test_read_only_refuses_before_observation(cp):
    ctx=replace(cp.ctx,read_only=True)
    with pytest.raises(PersistenceError):AuroraMessages(ctx).compact('root',[summary])
    assert not cp.requests


@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_read_refusal_never_falls_back(cp,call,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    with pytest.raises(PersistenceError):call([summary])
    assert cp.commits==0 and not [p for p,b in cp.requests if p==PATH+'replace']


def assert_oracle(cp,call,replacement,kwargs,setup=None):
    before,expected,sequence,active,items=oracle(replacement,kwargs,setup)
    cp.sessions,cp.messages=copy.deepcopy(before[0]);cp.sequence=before[1]
    result=call(replacement,**kwargs)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.active_count==active
    assert result.rows==tuple(_stamp(m,{}) for m in items)


@pytest.mark.parametrize('claim',['exact','rewrite_current','rewrite_stale','rewrite_unknown','wrong_sidecar','row_address','anonymous'])
@pytest.mark.parametrize('covered',[False,True])
def test_tail_claim_proves_current_occurrence_and_replay(cp,call,claim,covered):
    source=cp.messages[1]
    message=carry_second
    if claim.startswith('rewrite'):
        message=replace(message,content='header\ndropped\nfooter',compressed_summary=True,
            db_row_snapshot=transcript_row_snapshot(source) if claim=='rewrite_current' else ('stale' if claim=='rewrite_stale' else None))
    elif claim=='wrong_sidecar':message=replace(message,api_content='another generation')
    elif claim=='row_address':message=replace(message,repair_target=2)
    elif claim=='anonymous':message=replace(message,message_uid='not-source')
    kwargs=dict(carried_tail_count=1)
    if covered:kwargs['coverage']=HeldCoverage(covered_ids=(1,))
    else:kwargs['watermark']=Watermark(1)
    assert_oracle(cp,call,[summary,message],kwargs)


@pytest.mark.parametrize('seed',range(24))
def test_varied_raw_generations_match_whole_database(cp,call,seed):
    import random
    import json
    rng=random.Random(seed)
    records=[]
    for index in range(8):
        role=rng.choice(['user','assistant','tool'])
        calls=json.dumps([{'id':'provider','type':'function','function':{'name':'x','arguments':'{}'}}]) if role=='assistant' else None
        records.append((role,rng.choice(['same','other','line\ntext','\x00json:reserved']),float(rng.choice([42,43,44])),
            rng.choice([0,1]),rng.choice([0,1]),rng.choice(['first','second','dupe']),calls,
            'provider' if role=='tool' else None, bytes([seed,index]) if index%2 else None))
    def setup(conn):
        for role,content,ts,active,compacted,uid,calls,call_id,identity in records:
            conn.execute('INSERT INTO messages(session_id,role,content,timestamp,active,compacted,message_uid,tool_calls,tool_call_id,display_identity,api_content,display_metadata,token_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                ('root',role,content,ts,active,compacted,uid,calls,call_id,identity,'verbatim\x00sidecar','{"raw":[1,2]}',17))
        conn.execute("UPDATE sessions SET message_count=13,tool_call_count=7 WHERE id='root'")
    kwargs=dict(watermark=Watermark(rng.choice([0,1,2,21,24,100])),carried_tail_count=rng.choice([0,1,2]))
    if seed%3==0:kwargs['coverage']=HeldCoverage(covered_ids=(1,21,23))
    if seed%4==0:kwargs['carried']=(HeldMessage('user','kept',timestamp=42.),)
    assert_oracle(cp,call,[summary,carry_second],kwargs,setup)


@pytest.mark.parametrize('mode',['closed','turn_lease','native_lease','dead_lock_unfenced'])
def test_compact_preserves_original_unfenced_guard_contract(cp,call,mode):
    # Unlike replacement/append, original compact has only its explicit
    # compression lock and held-row CAS fences; do not invent extra guards.
    if mode=='closed':cp.sessions[0].update(ended_at=43.,end_reason='compression')
    if mode=='turn_lease':cp.workers['turn_leases']=[dict(conversation_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)]
    if mode=='native_lease':cp.native_lease=dict(session_id='root',conversation_id='root',holder='opaque-live',acquired_at=1.,expires_at=1e20)
    if mode=='dead_lock_unfenced':cp.workers['compression_locks']=[dict(session_id='root',holder='opaque',acquired_at=1.,expires_at=2.)]
    workers=copy.deepcopy(cp.workers);native=copy.deepcopy(cp.native_lease)
    call([summary])
    assert cp.workers==workers and cp.native_lease==native and cp.commits==1


def test_default_timestamp_uses_host_clock_once_per_attempt(cp,call,monkeypatch):
    monkeypatch.setattr('time.time',lambda:1700000123.)
    assert_oracle(cp,call,[replace(summary,timestamp=None),replace(carry_second,timestamp=None)],{})

