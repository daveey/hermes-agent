"""Whole public gateway/keyed readers against their actual original transaction."""
import copy
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora import test_catalog_metrics_physical as helpers
from tests.persistence.aurora import test_transcript_physical_write as network
from tests.persistence.aurora.test_binding_original_cells import tagged

cp=helpers.cp
loopback_only=network.loopback_only
PATH=helpers.PATH

KINDS=('normal','empty','tie','older_live','null_key','empty_key','blob_key','source_case',
       'blob_source','unicode_source','hidden_archive','future_activity','message_activity',
       'null_activity','bad_activity','prompt_join','tool_join','foreign_label','null_prompt',
       'blob_start','null_end','equal_activity','duplicate','first_null','json5','malformed',
       'blob_json','blob_invalid_utf8','nul_json','nested','array','quoted','compression','false_value')


def database(kind):
    conn=helpers.database('empty')
    if kind=='empty':return conn
    conn.execute("INSERT INTO sessions(id,source,started_at,session_key,model_config,title) VALUES"
                 "('old','telegram',1700000001.,'peer','{\"marker\":true}','old'),"
                 "('new','telegram',1700000002.,'peer','{\"marker\":0}','new'),"
                 "('other','local',1700000003.,'different','{\"marker\":null}','other')")
    conn.execute("INSERT INTO messages(session_id,role,content,timestamp,active,compacted) VALUES('old','user','inactive',1700000010.,0,0)")
    changes={
        'tie':"UPDATE sessions SET started_at=1700000002. WHERE id='old'",
        'older_live':"UPDATE sessions SET ended_at=1700000030. WHERE id='new'",
        'null_key':"UPDATE sessions SET session_key=NULL WHERE id='new'",
        'empty_key':"UPDATE sessions SET session_key='' WHERE id='new'",
        'blob_key':"UPDATE sessions SET session_key=CAST('peer' AS BLOB) WHERE id='new'",
        'source_case':"UPDATE sessions SET source='TeLeGrAm' WHERE id='new'",
        'blob_source':"UPDATE sessions SET source=CAST('TELEGRAM' AS BLOB) WHERE id='new'",
        'unicode_source':"UPDATE sessions SET source='TÉLÉGRAM' WHERE id='new'",
        'hidden_archive':"UPDATE sessions SET hidden=1,archived=1",
        'future_activity':"UPDATE sessions SET last_activity_at=9e200",
        'message_activity':"INSERT INTO messages(session_id,role,content,timestamp) VALUES('new','assistant','newer',1700000020.)",
        'null_activity':"UPDATE sessions SET last_activity_at=NULL",
        'bad_activity':"UPDATE sessions SET last_activity_at='junk',started_at=-1",
        'prompt_join':"UPDATE sessions SET system_prompt_hash='body',system_prompt='stale'",
        'tool_join':"UPDATE sessions SET tool_names='body'",
        'foreign_label':"UPDATE sessions SET profile_name='not-this-owner'",
        'null_prompt':"UPDATE sessions SET system_prompt_hash='absent'",
        'blob_start':"UPDATE sessions SET started_at=X'37' WHERE id='new'",
        'null_end':"UPDATE sessions SET ended_at=0 WHERE id='new'",
        'equal_activity':"UPDATE sessions SET last_activity_at=1700000050.",
        'duplicate':"UPDATE sessions SET model_config='{\"marker\":0,\"marker\":null}'",
        'first_null':"UPDATE sessions SET model_config='{\"marker\":null,\"marker\":1}'",
        'json5':"UPDATE sessions SET model_config=\"{marker:'value'}\"",
        'malformed':"UPDATE sessions SET model_config='{broken'",
        'blob_json':"UPDATE sessions SET model_config=CAST('{\"marker\":0}' AS BLOB)",
        'nul_json':"UPDATE sessions SET model_config='{\"marker\":0}'||char(0)||'junk'",
        'nested':"UPDATE sessions SET model_config='{\"a\":{\"b\":1},\"a.b\":2}'",
        'array':"UPDATE sessions SET model_config='{\"a\":[null,0,{},false]}'",
        'quoted':"UPDATE sessions SET model_config='{\"a.b\":null,\"quote\\\"x\":1}'",
        'compression':"UPDATE sessions SET end_reason='compression' WHERE id='new'",
        'false_value':"UPDATE sessions SET model_config='{\"marker\":false}'",
    }
    if kind in changes:conn.execute(changes[kind])
    if kind=='blob_invalid_utf8':conn.execute('UPDATE sessions SET model_config=?',(b'{"marker":0,"x":"\xff"}',))
    conn.execute("INSERT INTO system_prompts(hash,prompt) VALUES('body','resolved prompt')")
    return conn


def wire(conn):
    value=helpers.wire(conn)
    value['prompts']=[{k:tagged(v) if k!='source_row_order' else v for k,v in dict(row).items()}
                      for row in conn.execute('SELECT rowid AS source_row_order,hash,prompt FROM system_prompts')]
    return value


def original(conn):
    holder=SimpleNamespace(_conn=conn,db_path=Path('/unused/state.db'),flush_for_read=lambda:None,
        _read_ctx=lambda:nullcontext(conn),_read_one=lambda sql,args=():conn.execute(sql,args).fetchone(),
        _read_all=lambda sql,args=():conn.execute(sql,args).fetchall())
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda:holder))


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('platform,active',[(None,False),(None,True),('telegram',False),('TELEGRAM',True),('télégram',False),('',False)])
def test_gateway_preserves_original_max_per_key_before_filters_and_same_cut_prompt(cp,kind,platform,active):
    with database(kind) as conn:
        cp.value=wire(conn);expected=original(conn).list_gateway_sessions(platform=platform,active_only=active)
    assert AuroraSessions(cp.ctx).list_gateway_sessions(platform=platform,active_only=active)==expected
    assert cp.requests==[(PATH,dict(install_id='b'*32,profile_home=str(cp.ctx.scope.profile_dir)))]


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('key',['marker','a.b','"a.b"','a[0]','a[1]','a[#-1]','a[#]','absent'])
@pytest.mark.parametrize('limit',[None,0,1,10])
def test_keyed_catalogue_uses_json1_first_labels_null_and_path_not_python_membership(cp,kind,key,limit):
    with database(kind) as conn:
        cp.value=wire(conn)
        repo=original(conn)
        expected=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    repo=AuroraSessions(cp.ctx)
    actual=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    assert actual==expected
    assert len(cp.requests)==(0 if limit == 0 else 1)


@pytest.mark.parametrize('kind',KINDS)
@pytest.mark.parametrize('sid',['old','new','other','absent'])
def test_last_active_is_trusted_message_and_heartbeat_not_started_or_projected_counter(cp,kind,sid):
    with database(kind) as conn:cp.value=wire(conn);expected=original(conn).last_active(sid)
    assert AuroraSessions(cp.ctx).last_active(sid)==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('key,config',[
    ('""', '{"":1}'), ('"a\\\"b"', '{"a\\\"b":1}'),
    ('"a\\\\b"', '{"a\\\\b":1}'), ('"\\u00e9"', '{"é":1}'),
    ('a[#-0]', '{"a":[1]}'), ('a[#-00]', '{"a":[1]}'),
    ('a['+'9'*5000+']', '{"a":[1]}'), ('a['+'0'*5000+'0]', '{"a":[1]}'),
    ('missing[', '{}'), ('missing.', '{}'), ('a.b[', '{"a":{}}'),
    ('a[', '{"a":null}'), ('a[-1]', '{"a":"text"}'), ('a[+0]', '{"a":{}}'),
    ('a[0][', '{"a":[null]}'), ('a[0].b[', '{"a":[{"b":"str"}]}'),
    ('a', '{"a\\u0000b":1}'), ('"a\\u0000b"', '{"a":1}'),
    ('a[0].b', '{"a":[{"b\\u0000suffix":false}]}'),
])
@pytest.mark.parametrize('limit',[None,1])
def test_review_path_counterexamples_match_original_public(cp,key,config,limit):
    with database('normal') as conn:
        conn.execute('UPDATE sessions SET model_config=?',(config,))
        cp.value=wire(conn);repo=original(conn)
        expected=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    repo=AuroraSessions(cp.ctx)
    actual=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    assert actual==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('key',['','a[','missing.'])
@pytest.mark.parametrize('limit',[0,-1])
def test_nonpositive_recent_limit_is_pure_noop_even_with_invalid_path_or_dead_cp(cp,key,limit):
    cp.reply=409,dict(detail=dict(reason='storage_unavailable'))
    assert AuroraSessions(cp.ctx).recent_model_config_key_ids(key,limit)==()
    assert cp.requests==[]


@pytest.mark.parametrize('config,key',[
    ('{"marker":'+'['*999+'0'+']'*999+'}', 'marker'),
    ('{"marker":'+'9'*5000+'}', 'marker'),
    ('{"a":[null,{"b":false},["x,y","\\\"",{},null]]}', 'a[1].b'),
    ('{"a":[null,{"b":false},["x,y","\\\"",{},null]]}', 'a[2][2]'),
    ('{"a":[null,{"b":false},["x,y","\\\"",{},null]]}', 'a[2][#-1]'),
])
@pytest.mark.parametrize('limit',[None,1])
def test_iterative_keyed_lookup_preserves_deep_numeric_and_nested_tokens(cp,config,key,limit):
    with database('normal') as conn:
        conn.execute('UPDATE sessions SET model_config=?',(config,))
        cp.value=wire(conn);repo=original(conn)
        expected=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    repo=AuroraSessions(cp.ctx)
    actual=repo.session_ids_with_model_config_key(key) if limit is None else repo.recent_model_config_key_ids(key,limit)
    assert actual==expected
    assert len(cp.requests)==1


VERBS=('gateway','keyed','recent','last')

def call(repo,verb):
    if verb=='gateway':return repo.list_gateway_sessions(active_only=False)
    if verb=='keyed':return repo.session_ids_with_model_config_key('marker')
    if verb=='recent':return repo.recent_model_config_key_ids('marker',1)
    return repo.last_active('old')


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('status,reason',[(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_unknown_readiness_and_owner_refusal_never_fallback_empty_or_reread(cp,verb,status,reason):
    cp.reply=status,dict(detail=dict(reason=reason))
    result=None
    try:result=call(AuroraSessions(cp.ctx),verb)
    except PersistenceError as exc:result=exc
    assert isinstance(result,PersistenceError)
    assert len(cp.requests)==(2 if (status,reason)==(409,'storage_unavailable') else 1)
    if len(cp.requests)==2:
        assert cp.requests[1] == (PATH.removesuffix('catalog/read')+'pages/read', cp.requests[0][1])
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('verb',VERBS)
def test_readonly_fresh_cut_then_ready_empty(cp,verb):
    repo=AuroraSessions(replace(cp.ctx,read_only=True))
    with database('normal') as conn:cp.value=wire(conn);expected=call(original(conn),verb)
    assert call(repo,verb)==expected
    with database('empty') as conn:cp.value=wire(conn);expected=call(original(conn),verb)
    assert call(repo,verb)==expected
    assert len(cp.requests)==2


@pytest.mark.parametrize('verb',VERBS)
@pytest.mark.parametrize('damage',['shape','timestamp','session_id','prompt_revision','prompt_duplicate'])
def test_corrupt_complete_cut_refuses_instead_of_partial_success(cp,verb,damage):
    with database('normal') as conn:value=wire(conn)
    if damage=='shape':value['messages'][0]['extra']=0
    if damage=='timestamp':value['messages'][0]['timestamp']=['integer','01']
    if damage=='session_id':value['messages'][0]['session_id']=True
    if damage=='prompt_revision':value['prompt_revision']=True
    if damage=='prompt_duplicate':value['prompts']*=2
    cp.override=value
    with pytest.raises(PersistenceError):call(AuroraSessions(cp.ctx),verb)
    assert len(cp.requests)==1


@pytest.mark.parametrize('verb',VERBS)
def test_dead_cp_does_not_touch_retained_database_path(cp,verb):
    transport=helpers.AuroraTransport(client=helpers.ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        with pytest.raises(PersistenceError):call(AuroraSessions(replace(cp.ctx,transport=transport)),verb)
        assert cp.requests==[] and not cp.ctx.scope.profile_dir.exists()
    finally:transport.close()
