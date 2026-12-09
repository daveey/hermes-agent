"""Whole public observation writers against their original SQLite transactions."""
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store import sessions as original
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


def holder(conn):
    def write(sql, params, **kw):
        return conn.execute(sql, params).rowcount
    return SimpleNamespace(_execute_write=lambda fn: fn(conn), _write_sql=write,
        _write_rowcount=write, _read_one=lambda sql,args:conn.execute(sql,args).fetchone(),
        _ACTIVITY_WRITE_PATIENCE_S=1)


def seed(cp, values):
    with helpers.database() as conn:
        for key,value in values.items():
            conn.execute(f'UPDATE sessions SET {key}=? WHERE id=?',(value,'root'))
        cp.sessions[:],cp.messages[:]=helpers.rows(conn)


def oracle(values, action):
    with helpers.database() as conn:
        for key,value in values.items():
            conn.execute(f'UPDATE sessions SET {key}=? WHERE id=?',(value,'root'))
        result=action(holder(conn))
        return helpers.rows(conn),result


@pytest.mark.parametrize('prior',[None,3.,5.,7.,'malformed',b'blob',float('inf')])
@pytest.mark.parametrize('at',[4.,5.,8.,float('nan'),float('inf'),float('-inf')])
@pytest.mark.parametrize('labels',[(None,None),('  running  ','tool'),('x'*400,'invalid'),('raw\x00label','api')])
def test_touch_preserves_complete_original_transition(cp,prior,at,labels):
    description,provenance=labels
    values=dict(last_activity_at=prior,last_activity_description='old',last_activity_provenance='tool')
    seed(cp,values)
    expected,result=oracle(values,lambda h:original.touch_session_activity(h,'root',at,description=description,provenance=provenance))
    actual=AuroraSessions(cp.ctx).touch_activity('root',at,description=description,provenance=provenance)
    assert (cp.sessions,cp.messages)==expected and actual==result
    assert cp.sequence==19 and cp.workers=={k:[] for k in cp.workers}
    assert not [p for p,b in cp.requests if not p.startswith('/v1/coordination/')]


@pytest.mark.parametrize('description',[None,'','label',b'blob',0])
@pytest.mark.parametrize('provenance',[None,'','unknown','tool',b'blob'])
def test_clear_retains_epoch_and_original_empty_unknown_cells(cp,description,provenance):
    values=dict(last_activity_at=1700000000.0000002,last_activity_description=description,last_activity_provenance=provenance)
    seed(cp,values)
    expected,result=oracle(values,lambda h:original.clear_session_activity_labels(h,'root'))
    actual=AuroraSessions(cp.ctx).clear_activity_labels('root')
    assert (cp.sessions,cp.messages)==expected and actual==result
    assert cp.sequence==19
    if (cp.sessions,cp.messages)==oracle(values,lambda h:None)[0]:assert cp.commits==0


@pytest.mark.parametrize('old_cwd',[None,'/same','/other',b'/same'])
@pytest.mark.parametrize('replace_git_meta',[False,True])
@pytest.mark.parametrize('git',[(None,None),(' b ',' r '),('',''),('b\x00suffix','r\x00suffix')])
@pytest.mark.parametrize('generation',[0,4,'5junk',2**63-1])
def test_cwd_claim_keeps_original_generation_and_metadata(cp,old_cwd,replace_git_meta,git,generation):
    branch,root=git
    values=dict(cwd=old_cwd,git_branch='old',git_repo_root='old-root',git_metadata_generation=generation)
    seed(cp,values)
    expected,result=oracle(values,lambda h:original.update_session_cwd(h,'root','/same',branch,root,replace_git_meta))
    actual=AuroraSessions(cp.ctx).update_cwd('root','/same',branch,root,replace_git_meta=replace_git_meta)
    assert (cp.sessions,cp.messages)==expected and actual==result
    assert cp.commits==1 and cp.sequence==19
    writes=[b for p,b in cp.requests if p==helpers.PATH+'session/patch']
    assert writes[0]['operation']=='session_observation'


@pytest.mark.parametrize('cwd',['/same','/other'])
@pytest.mark.parametrize('generation',[True,False,0,1,2,1.,'1'])
@pytest.mark.parametrize('git',[(None,None),(' b ',' r '),('',''),('b\x00suffix',None)])
def test_git_publish_uses_exact_cwd_generation_guard(cp,cwd,generation,git):
    branch,root=git
    values=dict(cwd='/same',git_branch='old',git_repo_root='old-root',git_metadata_generation=1)
    seed(cp,values)
    expected,result=oracle(values,lambda h:original.publish_session_git_metadata(h,'root',cwd,generation,branch,root))
    actual=AuroraSessions(cp.ctx).publish_git_metadata('root',cwd,generation,branch,root)
    assert (cp.sessions,cp.messages)==expected and actual==result
    assert cp.sequence==19


@pytest.mark.parametrize('operation',['touch','clear','cwd','git'])
@pytest.mark.parametrize('reason',['storage_unavailable','owner_mismatch','stale_epoch'])
def test_refusals_touch_no_sqlite_and_never_become_absence(cp,operation,reason):
    cp.read_reply=409,dict(detail=dict(reason=reason))
    actions=dict(touch=lambda r:r.touch_activity('root',5),clear=lambda r:r.clear_activity_labels('root'),
        cwd=lambda r:r.update_cwd('root','/next'),git=lambda r:r.publish_git_metadata('root','/same',1,'branch'))
    refused=False
    try:actions[operation](AuroraSessions(cp.ctx))
    except PersistenceError:refused=True
    assert refused
    assert cp.commits==0 and len([p for p,b in cp.requests if p==helpers.PATH+'session/read'])==1


@pytest.mark.parametrize('reply',[(0,{}),(500,{}),(200,b'bad'),(200,{'revisions':{}})])
def test_committed_unknown_never_replays_or_rereads(cp,reply):
    cp.reply=reply
    with pytest.raises(PersistenceError):AuroraSessions(cp.ctx).update_cwd('root','/new')
    assert cp.commits==1
    assert len([p for p,b in cp.requests if p==helpers.PATH+'session/read'])==1
    assert len([p for p,b in cp.requests if p==helpers.PATH+'session/patch'])==1


def test_conflict_recomputes_and_readonly_does_not_observe(cp):
    with pytest.raises(PersistenceError):AuroraSessions(replace(cp.ctx,read_only=True)).update_cwd('root','/next')
    assert not cp.requests
    cp.conflicts=1
    assert AuroraSessions(cp.ctx).update_cwd('root','/next')==1
    assert cp.commits==1 and len([p for p,b in cp.requests if p==helpers.PATH+'session/read'])==2


def test_missing_rows_are_noop_without_publish(cp):
    cp.sessions[:]=[r for r in cp.sessions if r['id']!='root']
    cp.messages[:]=[r for r in cp.messages if r['session_id']!='root']
    repo=AuroraSessions(cp.ctx)
    assert repo.touch_activity('root',5) is None
    assert repo.clear_activity_labels('root') is None
    assert repo.update_cwd('root','/next') is None
    assert repo.publish_git_metadata('root','/next',1,'branch') is False
    assert cp.commits==0


def test_overflowed_cwd_generation_is_not_publish_authority(cp):
    values=dict(cwd='/same',git_metadata_generation=2**63-1)
    seed(cp,values)
    with helpers.database() as conn:
        conn.execute("UPDATE sessions SET cwd='/same',git_metadata_generation=? WHERE id='root'",(2**63-1,))
        h=holder(conn)
        generation=original.update_session_cwd(h,'root','/same')
        assert generation==2**63
        with pytest.raises(OverflowError):
            original.publish_session_git_metadata(h,'root','/same',generation,'new')
    repo=AuroraSessions(cp.ctx)
    assert repo.update_cwd('root','/same')==generation
    before=copy.deepcopy(helpers.wire(cp));reads=len(cp.requests)
    refused=False
    try:repo.publish_git_metadata('root','/same',generation,'new')
    except PersistenceError:refused=True
    assert refused and helpers.wire(cp)==before and len(cp.requests)==reads
