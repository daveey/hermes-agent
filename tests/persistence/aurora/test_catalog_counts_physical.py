"""Physical filtered counts: public SQLite differential, not projected totals."""
import copy
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.conversation.sessions import SessionCountQuery
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation.sessions import SQLiteSessionRepository
from tests.persistence.aurora import test_catalog_metrics_physical as helpers
from tests.persistence.aurora.listing_wire import METADATA_PATH, PATH as LISTING_PATH

cp = helpers.cp
PATH = helpers.PATH

QUERIES = (
    SessionCountQuery(), SessionCountQuery(include_archived=True),
    SessionCountQuery(archived_only=True), SessionCountQuery(exclude_children=True),
    SessionCountQuery(exclude_children=True, include_subagents=True),
    SessionCountQuery(sources=('local',)),
    SessionCountQuery(sources=('local',), local_created_sources=('cli',)),
    SessionCountQuery(sources=('cli',), local_created_sources=('cli',)),
    SessionCountQuery(sources=('cli', 'local'), local_created_sources=('desktop',)),
    SessionCountQuery(local_created_sources=('desktop',)),
    SessionCountQuery(sources=('local',), local_created_sources=()),
    SessionCountQuery(exclude_sources=('tool',)), SessionCountQuery(exclude_sources=('cli','local')),
    SessionCountQuery(cwd_prefix='/work'), SessionCountQuery(cwd_prefix='/WORK/'),
    SessionCountQuery(cwd_prefix='/w_rk'), SessionCountQuery(cwd_prefix='/w%rk'),
    SessionCountQuery(cwd_prefix='C:\\work\\'), SessionCountQuery(cwd_prefix='/work\x00ignored'),
    SessionCountQuery(min_message_count=1), SessionCountQuery(min_message_count=3),
    SessionCountQuery(min_message_count=-1),
    SessionCountQuery(min_message_count=3, exclude_children=True),
    SessionCountQuery(min_message_count=3, exclude_children=True, include_subagents=True),
)
KINDS = ('normal', 'empty', 'archive', 'odd_archive', 'empty_source',
    'space_source', 'blob_source', 'local_cli', 'local_unknown', 'subagent',
    'branch', 'legacy_branch', 'legacy_branch_early', 'reset', 'legacy_reset',
    'legacy_reset_wrong_peer', 'delegate', 'duplicate_first_null', 'json5_marker',
    'blob_marker', 'malformed_config', 'floor', 'floor_branch', 'floor_delegate',
    'floor_tool', 'floor_reset', 'floor_cycle', 'blob_counter', 'cwd_descendant',
    'cwd_sibling', 'cwd_windows', 'cwd_percent', 'cwd_underscore', 'cwd_blob',
    'cwd_nul', 'superseded', 'receipt_wrong_prefix', 'receipt_malformed',
    'receipt_duplicate', 'receipt_no_reset', 'receipt_nonstrings', 'foreign_label',
    'receipt_string_array', 'receipt_duplicate_first_short', 'empty_parent', 'branch_null_end',
    'reset_empty_peer', 'reset_blob_peer', 'marker_zero', 'marker_false', 'marker_empty',
    'branch_nul_doc', 'unicode_cwd', 'blob_counter_floor', 'floor_grandchild', 'floor_branch_parent',
    'blob_marker_invalid_utf8', 'cwd_blob_invalid_utf8')


def database(kind):
    conn = helpers.database('empty' if kind == 'empty' else 'normal')
    changes = {
        'archive': "UPDATE sessions SET archived=1 WHERE id='z-root'",
        'odd_archive': "UPDATE sessions SET archived=2 WHERE id='z-root'",
        'null_source': "UPDATE sessions SET source=NULL WHERE id='z-root'",
        'empty_source': "UPDATE sessions SET source='' WHERE id='z-root'",
        'space_source': "UPDATE sessions SET source=' cli ' WHERE id='z-root'",
        'blob_source': "UPDATE sessions SET source=X'636c69' WHERE id='z-root'",
        'local_cli': "UPDATE sessions SET source='local',created_source='cli' WHERE id='z-root'",
        'local_unknown': "UPDATE sessions SET source='local',created_source='unknown' WHERE id='z-root'",
        'subagent': "UPDATE sessions SET source='subagent',created_source='subagent' WHERE id='child'",
        'branch': "UPDATE sessions SET model_config='{\"_branched_from\":\"z-root\"}' WHERE id='child'",
        'legacy_branch': "UPDATE sessions SET end_reason='branched',ended_at=1700000002. WHERE id='z-root'",
        'legacy_branch_early': "UPDATE sessions SET end_reason='branched',ended_at=1700000004. WHERE id='z-root'",
        'reset': "UPDATE sessions SET model_config='{\"_reset_from\":\"z-root\"}' WHERE id='child'",
        'legacy_reset': "UPDATE sessions SET session_key='peer'",
        'legacy_reset_wrong_peer': "UPDATE sessions SET session_key=id",
        'delegate': "UPDATE sessions SET model_config='{\"_delegate_from\":\"z-root\"}' WHERE id='child'",
        'duplicate_first_null': "UPDATE sessions SET model_config='{\"_delegate_from\":null,\"_delegate_from\":\"z-root\"}' WHERE id='child'",
        'json5_marker': "UPDATE sessions SET model_config=\"{_branched_from:'z-root'}\" WHERE id='child'",
        'blob_marker': "UPDATE sessions SET model_config=CAST('{\"_branched_from\":\"z-root\"}' AS BLOB) WHERE id='child'",
        'malformed_config': "UPDATE sessions SET model_config='{broken' WHERE id='child'",
        'blob_counter': "UPDATE sessions SET message_count=X'30' WHERE id='z-root'",
        'cwd_descendant': "UPDATE sessions SET cwd='/work/sub' WHERE id='child'",
        'cwd_sibling': "UPDATE sessions SET cwd='/workspace' WHERE id='child'",
        'cwd_windows': "UPDATE sessions SET cwd='C:\\work\\sub' WHERE id='child'",
        'cwd_percent': "UPDATE sessions SET cwd='/w%rk/sub' WHERE id='child'",
        'cwd_underscore': "UPDATE sessions SET cwd='/w_rk/sub' WHERE id='child'",
        'cwd_blob': "UPDATE sessions SET cwd=X'2f776f726b2f737562' WHERE id='child'",
        'cwd_nul': "UPDATE sessions SET cwd='/work'||char(0)||'tail' WHERE id='child'",
        'foreign_label': "UPDATE sessions SET profile_name='foreign-label'",
        'empty_parent': "UPDATE sessions SET parent_session_id='' WHERE id='child'",
        'branch_null_end': "UPDATE sessions SET end_reason='branched',ended_at=NULL WHERE id='z-root'",
        'reset_empty_peer': "UPDATE sessions SET session_key='',end_reason='session_reset'",
        'reset_blob_peer': "UPDATE sessions SET session_key=X'70656572',end_reason='session_reset'",
        'marker_zero': "UPDATE sessions SET model_config='{\"_delegate_from\":0}' WHERE id='child'",
        'marker_false': "UPDATE sessions SET model_config='{\"_branched_from\":false}' WHERE id='child'",
        'marker_empty': "UPDATE sessions SET model_config='{\"_branched_from\":\"\"}' WHERE id='child'",
        'branch_nul_doc': "UPDATE sessions SET model_config='{\"_branched_from\":\"z-root\"}'||char(0)||'junk' WHERE id='child'",
        'unicode_cwd': "UPDATE sessions SET cwd='/WÖRK/sub' WHERE id='child'",
        'blob_counter_floor': "UPDATE sessions SET message_count=X'30' WHERE id='child'",
    }
    if kind in changes:
        conn.execute(changes[kind])
    if kind in ('legacy_reset', 'legacy_reset_wrong_peer'):
        conn.execute("UPDATE sessions SET end_reason='session_switch' WHERE id='z-root'")
    if kind.startswith('floor'):
        conn.execute("UPDATE sessions SET end_reason='compression',message_count=0 WHERE id='z-root'")
        conn.execute("UPDATE sessions SET message_count=5 WHERE id='child'")
        if kind == 'floor_cycle':
            conn.execute("UPDATE sessions SET parent_session_id='child' WHERE id='z-root'")
            conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='child'")
        if kind == 'floor_tool':
            conn.execute("UPDATE sessions SET source='tool' WHERE id='child'")
        for suffix, marker in (('branch','_branched_from'), ('delegate','_delegate_from'), ('reset','_reset_from')):
            if kind == 'floor_'+suffix:
                conn.execute("UPDATE sessions SET model_config=? WHERE id='child'", (json.dumps({marker:'z-root'}),))
    if kind == 'blob_marker_invalid_utf8':
        conn.execute("UPDATE sessions SET model_config=? WHERE id='child'", (b'{"_branched_from":"x","other":"\xff"}',))
    if kind == 'cwd_blob_invalid_utf8':
        conn.execute("UPDATE sessions SET cwd=? WHERE id='child'", (b'/\xc0\xaf/sub',))
    if kind == 'floor_grandchild':
        conn.execute("UPDATE sessions SET end_reason='compression',message_count=0 WHERE id='child'")
        conn.execute("INSERT INTO sessions(id,source,started_at,parent_session_id,message_count) VALUES('grandchild','cli',1700000004.,'child',5)")
    if kind == 'floor_branch_parent':
        conn.execute("UPDATE sessions SET model_config='{\"_branched_from\":\"ancestor\"}' WHERE id='z-root'")
    if kind.startswith('receipt') or kind == 'superseded':
        conn.execute("UPDATE sessions SET end_reason=? WHERE id='z-root'", ('compression' if kind=='receipt_no_reset' else 'session_reset',))
        key = ('other:' if kind=='receipt_wrong_prefix' else 'gateway.local_policy.v1:')+'z-root'
        raw = json.dumps(dict(session_id='z-root',lineage=['z-root','child']))
        if kind=='receipt_malformed': raw='{broken'
        if kind=='receipt_duplicate': raw='{"session_id":"z-root","lineage":["z-root","child"],"lineage":["child"]}'
        if kind=='receipt_string_array': raw=json.dumps(dict(session_id='z-root',lineage='["z-root","child"]'))
        if kind=='receipt_duplicate_first_short': raw='{"session_id":"z-root","lineage":[],"lineage":["z-root","child"]}'
        if kind=='receipt_nonstrings': raw='{"session_id":"z-root","lineage":["z-root",3]}'
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',(key,raw))
    return conn


def wire(conn):
    value = helpers.wire(conn)
    value['receipts'] = [dict(row) for row in conn.execute('SELECT key,value FROM state_meta ORDER BY rowid')]
    return value


def original(conn):
    holder = SimpleNamespace(_conn=conn, _read_ctx=lambda:nullcontext(conn),
        _read_one=lambda sql,args=():conn.execute(sql,args).fetchone(),
        _read_all=lambda sql,args=():conn.execute(sql,args).fetchall())
    return SQLiteSessionRepository(SimpleNamespace(holder=lambda:holder))


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('query', QUERIES)
def test_public_filtered_count_matches_original(cp, kind, query):
    with database(kind) as conn:
        cp.value = wire(conn)
        expected = original(conn).count_sessions(query)
    assert AuroraSessions(cp.ctx).count_sessions(query) == expected
    assert cp.requests[0] == (METADATA_PATH, dict(install_id='b'*32,
        profile_home=str(cp.ctx.scope.profile_dir), limit=1000, after=None))
    assert [path for path,_ in cp.requests[1:]] == ([LISTING_PATH+'receipts/page'] if query.exclude_children else [])


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('flags', [(False,False,False),(True,False,False),(False,True,False),(False,False,True),(True,True,True)])
def test_public_source_counts_preserve_literal_groups_and_order(cp, kind, flags):
    args = dict(zip(('include_archived','archived_only','exclude_children'),flags))
    with database(kind) as conn:
        cp.value = wire(conn)
        expected = original(conn).count_by_source(**args)
    assert list(AuroraSessions(cp.ctx).count_by_source(**args).items()) == list(expected.items())
    assert len(cp.requests)==1


@pytest.mark.parametrize('verb', ['count_sessions','count_by_source'])
@pytest.mark.parametrize('status,reason', [(409,'storage_unavailable'),(409,'owner_mismatch'),(500,'unknown'),(0,'disconnect')])
def test_refusal_unknown_and_owner_never_return_empty_or_retry(cp,verb,status,reason):
    cp.reply = status, dict(detail=dict(reason=reason))
    result = None
    try:result = getattr(AuroraSessions(cp.ctx),verb)()
    except PersistenceError as exc:result = exc
    assert isinstance(result, PersistenceError)
    assert len(cp.requests)==(2 if verb=='count_by_source' and (status,reason)==(409,'storage_unavailable') else 1)
    if len(cp.requests)==2:
        assert cp.requests[1] == (PATH.removesuffix('catalog/read')+'pages/read', cp.requests[0][1])
    assert not cp.ctx.scope.profile_dir.exists()


@pytest.mark.parametrize('verb', ['count_sessions','count_by_source'])
def test_readonly_refresh_and_empty_ready_cut(cp,verb):
    sessions = AuroraSessions(replace(cp.ctx,read_only=True))
    with database('normal') as conn:
        cp.value=wire(conn); expected=getattr(original(conn),verb)()
    assert getattr(sessions,verb)()==expected
    with database('empty') as conn:cp.value=wire(conn)
    assert getattr(sessions,verb)()==(0 if verb=='count_sessions' else {})
    assert len(cp.requests)==2


@pytest.mark.parametrize('verb',['count_by_source'])
@pytest.mark.parametrize('damage',['receipt_shape','receipt_duplicate','receipt_value','session_extra'])
def test_malformed_cut_is_not_partial_count(cp,verb,damage):
    cp.override=copy.deepcopy(cp.value)
    if damage=='receipt_shape':cp.override['receipts']=[{}]
    if damage=='receipt_duplicate':cp.override['receipts']=[dict(key='x',value='1')]*2
    if damage=='receipt_value':cp.override['receipts']=[dict(key='x',value=1)]
    if damage=='session_extra':cp.override['sessions'][0]['extra']=['null',None]
    with pytest.raises(PersistenceError):getattr(AuroraSessions(cp.ctx),verb)()
    assert len(cp.requests)==1


@pytest.mark.parametrize('damage',['row_shape','duplicate_id','activity_type','session_extra'])
def test_malformed_observation_is_not_partial_count(cp,damage):
    def damage_page(value):
        if damage=='row_shape': value['sessions']=[{}]
        if damage=='duplicate_id': value['sessions']*=2
        if damage=='activity_type': value['sessions'][0]['activity']['message_count']='bad'
        if damage=='session_extra': value['sessions'][0]['session']['extra']=['null',None]
    cp.damage=damage_page
    with pytest.raises(PersistenceError):AuroraSessions(cp.ctx).count_sessions()
    assert len(cp.requests)==1


@pytest.mark.parametrize('verb',['count_sessions','count_by_source'])
def test_dead_cp_never_touches_local_database(cp,verb):
    transport=helpers.AuroraTransport(client=helpers.ControlPlaneClient('http://127.0.0.1:4',token='fixture'))
    try:
        with pytest.raises(PersistenceError):getattr(AuroraSessions(replace(cp.ctx,transport=transport)),verb)()
        assert cp.requests==[]
        assert not cp.ctx.scope.profile_dir.exists()
    finally:transport.close()

@pytest.mark.parametrize('prefix', ['/�', '/��'])
def test_invalid_blob_cwd_uses_original_like_decoder(cp, prefix):
    query=SessionCountQuery(cwd_prefix=prefix)
    with database('cwd_blob_invalid_utf8') as conn:
        cp.value=wire(conn); expected=original(conn).count_sessions(query)
    assert AuroraSessions(cp.ctx).count_sessions(query)==expected
    assert len(cp.requests)==1


@pytest.mark.parametrize('verb', ['count_sessions', 'count_by_source'])
def test_duplicate_receipt_last_empty_lineage_refuses_instead_of_total(cp, verb):
    with database('superseded') as conn:
        conn.execute("UPDATE state_meta SET value=?", ('{"session_id":"z-root","lineage":["z-root","child"],"lineage":[]}',))
        with pytest.raises(IndexError):getattr(original(conn),verb)(exclude_children=True) if verb=='count_by_source' else original(conn).count_sessions(SessionCountQuery(exclude_children=True))
        cp.value=wire(conn)
    result = None
    try:
        result = getattr(AuroraSessions(cp.ctx),verb)(exclude_children=True) if verb=='count_by_source' else AuroraSessions(cp.ctx).count_sessions(SessionCountQuery(exclude_children=True))
    except PersistenceError as exc:result = exc
    assert isinstance(result, PersistenceError)
    assert len(cp.requests)==(2 if verb=='count_sessions' else 1)
