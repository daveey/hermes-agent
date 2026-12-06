"""Whole public runtime catalogue consumers against the original SQLite oracle."""
import copy
import json
from dataclasses import replace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import SessionWindow
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_catalog_listing_physical as listing

cp = listing.cp
loopback_only = listing.loopback_only
PATH = '/v1/coordination/runtime/sessions/original-cells/catalog/runtime-read'
COLUMNS = ('admission_id','seq','principal_id','request_id','target_session_id','status')


@pytest.fixture
def runtime_cp(cp, monkeypatch):
    cp.paths = {PATH, listing.PATH}
    monkeypatch.setattr(listing, 'PATH', PATH)
    return cp


def checked(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except PersistenceError as exc:
        assert False, f'Public operation refused a complete original runtime cut: {exc}'


def admission(conn, sid, request='cron:job:exec', principal='cron-owner', status='queued'):
    aid = 'a' + str(conn.execute('SELECT COUNT(*) FROM session_admissions').fetchone()[0])
    conn.execute('''INSERT INTO session_admissions(admission_id,request_id,principal_id,target_session_id,
        lineage_json,payload_json,payload_digest,intent,status,owner_epoch,generation)
        VALUES(?,?,?,?,'[]','{}','digest','queue',?,1,0)''', (aid,request,principal,sid,status))


def database(kind='normal'):
    conn = listing.database('normal')
    conn.execute("UPDATE sessions SET source='cron',message_count=0,cwd='/work/sub',git_repo_root=NULL")
    conn.execute("UPDATE sessions SET ended_at=1700000200. WHERE id='other'")
    conn.execute("INSERT INTO sessions(id,source,started_at,message_count) VALUES"
                 "('cron_job_20260921_120000','cron',1700000050.,0),"
                 "('cron__20260921_120000','cron',1700000040.,0),"
                 "('cron_job_not_a_time','cron',1700000030.,1)")
    admission(conn, 'old')
    admission(conn, 'new', 'cron:job:exec2', status='terminal')
    admission(conn, 'other', 'not-a-cron-request', 'human')
    if kind in ('hidden','archived'):
        conn.execute(f'UPDATE sessions SET {kind}=1')
    if kind == 'compression':
        conn.execute("UPDATE sessions SET end_reason='compression',ended_at=1700000030. WHERE id='old'")
        conn.execute("UPDATE sessions SET parent_session_id='old',last_activity_at=1700000900. WHERE id='new'")
    if kind == 'local':
        conn.execute("UPDATE sessions SET source='local',created_source='desktop' WHERE id='new'")
    if kind == 'prompt': conn.execute("UPDATE sessions SET system_prompt_hash='body',system_prompt='stale',tool_names='body'")
    if kind == 'empty':
        conn.execute('DELETE FROM session_admissions'); conn.execute('DELETE FROM messages'); conn.execute('DELETE FROM sessions')
    if kind == 'tie': conn.execute('UPDATE sessions SET started_at=1700000100.,last_activity_at=1700000100.')
    if kind in ('route','bad_receipt','duplicate','json5','nul_receipt','null_target'):
        raw = json.dumps({'entry':{'session_id':'other'}})
        if kind == 'bad_receipt': raw = '{bad'
        if kind == 'duplicate': raw = '{"entry":{"session_id":"other"},"entry":{"session_id":"new"}}'
        if kind == 'json5': raw = "{entry:{session_id:'other'}}"
        if kind == 'nul_receipt': raw += '\x00ignored'
        if kind == 'null_target': raw = '{"entry":{"session_id":null}}'
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', ('gateway.local_policy.v1:old',raw))
    return conn


def wire(conn):
    out = listing.wire(conn)
    out['source']['admissions'] = [dict(row) for row in conn.execute('SELECT '+','.join(COLUMNS)+' FROM session_admissions ORDER BY seq')]
    out['cut'] = listing._digest(out['source'])
    return out


def assert_one(cp):
    assert cp.requests == [(PATH,dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir)))]
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('kind', ['normal','hidden','archived','compression','local','prompt','empty','tie'])
@pytest.mark.parametrize('kwargs', [dict(),dict(skip_launch_stubs=True),dict(sources=('cron',)),
    dict(sources=('local','cron'),local_created_sources=('desktop',)),
    dict(sources=('local',),local_created_sources=('web',)),dict(workspace_key='/work'),
    dict(workspace_key='/WORK'),dict(workspace_key='/elsewhere'),dict(sources=())])
@pytest.mark.parametrize('window',[SessionWindow(limit=1),SessionWindow(limit=None),SessionWindow(limit=2,offset=1),SessionWindow(limit=0)])
def test_search_original_membership_activity_filters_before_window(runtime_cp,kind,kwargs,window):
    with database(kind) as conn:
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).search_sessions(window=window,**kwargs)
    before=copy.deepcopy(runtime_cp.value)
    assert checked(AuroraSessions(runtime_cp.ctx).search_sessions,window=window,**kwargs)==expected
    assert runtime_cp.value==before
    assert_one(runtime_cp)


@pytest.mark.parametrize('kind',['normal','hidden','archived','compression','local','prompt','empty','tie','route','bad_receipt','duplicate','json5','nul_receipt','null_target'])
@pytest.mark.parametrize('ids',[['old','new','other'],['missing','old','old'],[],['cron_job_20260921_120000']])
def test_live_listing_original_route_and_independent_pending(runtime_cp,kind,ids):
    with database(kind) as conn:
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).live_listing_facts(ids)
    assert checked(AuroraSessions(runtime_cp.ctx).live_listing_facts,ids)==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('first,second,policy',[
    ('cron:job:one',None,None),('bad','cron:job:two',None),
    ('cron:job:one:two',None,'job'),('cron:job:one:two',None,'job:one'),
    ('cron:job:one:two',None,None),('cron:job:one',None,'different'),
    ('cron::one',None,None),('cron:job:',None,None),('cron:job:one\x00tail',None,None),
])
@pytest.mark.parametrize('sid',['old','missing','cron_job_20260921_120000'])
def test_cron_identity_first_scheduler_admission_not_model_config(runtime_cp,first,second,policy,sid):
    with database() as conn:
        conn.execute('DELETE FROM session_admissions')
        conn.execute("UPDATE sessions SET model_config='{\"cron_job_id\":\"wrong\"}'")
        admission(conn,sid,first)
        if second is not None: admission(conn,sid,second)
        if policy is not None:
            raw=json.dumps({'policy':{'request_json':json.dumps({'cron_job':{'id':policy}})}})
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:'+sid,raw))
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).cron_run_identity(sid)
    assert checked(AuroraSessions(runtime_cp.ctx).cron_run_identity,sid)==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('kind',['normal','hidden','archived','compression','local','prompt','empty','tie'])
@pytest.mark.parametrize('job',['job','','job:with:colon','other'])
@pytest.mark.parametrize('window',[SessionWindow(limit=1),SessionWindow(limit=None),SessionWindow(limit=2,offset=1),SessionWindow(limit=0)])
def test_cron_listing_original_membership_not_identity_or_tip(runtime_cp,kind,job,window):
    with database(kind) as conn:
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).list_cron_job_runs(job,window)
    assert checked(AuroraSessions(runtime_cp.ctx).list_cron_job_runs,job,window)==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('verb',['search','live','identity','cron'])
@pytest.mark.parametrize('damage',['digest','missing','shape','duplicate','seq_bool','status','unknown','unready','owner'])
def test_refusal_never_empty_fallback_unknown_retry_or_sqlite(runtime_cp,verb,damage):
    with database() as conn: runtime_cp.value=wire(conn)
    responses={'unknown':(0,{}),'unready':(409,dict(detail=dict(reason='scope_not_ready'))),
               'owner':(409,dict(detail=dict(reason='scope_mismatch')))}
    if damage in responses:
        runtime_cp.reply=responses[damage]
    else:
        source=runtime_cp.value['source']; rows=source['admissions']
        mutations={
            'digest':lambda:runtime_cp.value.__setitem__('cut','0'*64),
            'missing':lambda:source.pop('admissions'),
            'shape':lambda:rows[0].__setitem__('request_id',[]),
            'duplicate':lambda:rows.append(rows[0]),
            'seq_bool':lambda:rows[0].__setitem__('seq',True),
            'status':lambda:rows[0].__setitem__('status','unknown-status'),
        }
        mutations[damage]()
    if damage not in ('digest','unknown','unready','owner'): runtime_cp.value['cut']=listing._digest(runtime_cp.value['source'])
    repo=AuroraSessions(runtime_cp.ctx)
    call={'search':lambda:repo.search_sessions(),'live':lambda:repo.live_listing_facts(['old']),
          'identity':lambda:repo.cron_run_identity('old'),'cron':lambda:repo.list_cron_job_runs('job')}[verb]
    refused=False
    try: call()
    except PersistenceError: refused=True
    assert refused, 'Complete original runtime cut is mandatory, never a projected/local fallback'
    assert_one(runtime_cp)


def test_readonly_handles_preserve_runtime_catalog_reads(runtime_cp):
    with database() as conn:
        runtime_cp.value=wire(conn); expected=listing.helpers.original(conn).search_sessions(skip_launch_stubs=True)
    assert checked(AuroraSessions(replace(runtime_cp.ctx,read_only=True)).search_sessions,skip_launch_stubs=True)==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('requests,policy,job',[
    (['cron:job:zzz','cron:job:aaa'],None,'job'),
    (['cron:job:zzz','cron:job:aaa'],None,''),
    (['cron:job:with:one'], 'job:with','job:with'),
    (['cron:job:with:one'], 'job','job'),
    (['cron:job:with:one'], None,'job'),
    (['cron::one'],None,''),(['cron:job:'],None,'job'),
    (['cron:job:a\x00tail'],None,'job'),
])
def test_cron_original_range_and_covering_index_execution(runtime_cp,requests,policy,job):
    with database() as conn:
        conn.execute('DELETE FROM session_admissions')
        for request in requests: admission(conn,'old',request)
        if policy is not None:
            raw=json.dumps({'policy':{'request_json':json.dumps({'cron_job':{'id':policy}})}})
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:old',raw))
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).list_cron_job_runs(job,SessionWindow(limit=None))
    assert checked(AuroraSessions(runtime_cp.ctx).list_cron_job_runs,job,SessionWindow(limit=None))==expected
    assert_one(runtime_cp)


def test_pending_does_not_depend_on_target_row_existence(runtime_cp):
    with database() as conn:
        admission(conn,'missing','not-cron','human','unknown')
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).live_listing_facts(['missing'])
    assert expected.rows=={} and expected.pending['missing']
    assert checked(AuroraSessions(runtime_cp.ctx).live_listing_facts,['missing'])==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('target,stored',[(1,'1'),(1.0,'1.0'),(True,'1'),({'x':1},'{"x":1}'),([1],'[1]'),(None,'null')])
def test_live_route_target_keeps_json_sql_text_affinity(runtime_cp,target,stored):
    with database() as conn:
        conn.execute('INSERT INTO sessions(id,source,started_at,ended_at) VALUES(?,\'cli\',1700000000.,1700000999.)',(stored,))
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:old',json.dumps({'entry':{'session_id':target}})))
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).live_listing_facts(['old'])
    assert checked(AuroraSessions(runtime_cp.ctx).live_listing_facts,['old'])==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('raw',[
    json.dumps({'entry':json.dumps({'session_id':'other'})}),
    json.dumps({'entry':json.dumps({'session_id':'other'})+'\x00ignored'}),
    json.dumps({'policy':json.dumps({'request_json':json.dumps({'cron_job':{'id':'job'}})})}),
    json.dumps({'policy':{'request_json':json.dumps({'cron_job':json.dumps({'id':'job'})})}}),
])
@pytest.mark.parametrize('verb',['live','identity','cron'])
def test_json_path_does_not_reparse_intermediate_json_strings(runtime_cp,raw,verb):
    with database() as conn:
        conn.execute('DELETE FROM session_admissions')
        admission(conn,'old','cron:job:one:two')
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',('gateway.local_policy.v1:old',raw))
        runtime_cp.value=wire(conn)
        oracle=listing.helpers.original(conn)
        def call(repo):
            if verb=='live': return repo.live_listing_facts(['old'])
            if verb=='identity': return repo.cron_run_identity('old')
            return repo.list_cron_job_runs('job',SessionWindow(limit=None))
        expected=call(oracle)
    assert checked(call,AuroraSessions(runtime_cp.ctx))==expected
    assert_one(runtime_cp)


@pytest.mark.parametrize('seq',[-(2**63),-1,0,2**63-1])
def test_signed_original_admission_sequences_are_not_new_clock_policy(runtime_cp,seq):
    with database() as conn:
        conn.execute('DELETE FROM session_admissions')
        admission(conn,'old')
        conn.execute('UPDATE session_admissions SET seq=?',(seq,))
        runtime_cp.value=wire(conn)
        expected=listing.helpers.original(conn).live_listing_facts(['old'])
    assert checked(AuroraSessions(runtime_cp.ctx).live_listing_facts,['old'])==expected
    assert_one(runtime_cp)
