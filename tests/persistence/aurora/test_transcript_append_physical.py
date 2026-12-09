"""Single append preserves source identity, source affinity and submit dedupe."""
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from persistence.conversation.messages import NewMessage
from persistence.core.errors import PersistenceError, TurnLeaseLost
from tests._fixtures.persistence_sqlite.conversation._store import messages as original
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp=helpers.cp
loopback_only=helpers.loopback_only


def oracle(message):
    with helpers.database() as conn:
        holder=SimpleNamespace(_execute_write=lambda fn,**kw:fn(conn),_TRANSCRIPT_WRITE_PATIENCE_S=1)
        mid=original.append_message(holder,'root',message.role,content=message.content,timestamp=message.timestamp,
            message_uid=message.message_uid,tool_calls=list(message.tool_calls),tool_name=message.tool_name,
            display_metadata=message.display_metadata,reasoning=message.reasoning,observed=message.observed)
        return helpers.rows(conn),mid


@pytest.mark.parametrize('content',['literal\x00json:marker',{'type':'structured','value':['🌊',1]},True,3,1.2345678901234567,None])
def test_append_matches_source_affinity_and_keeps_source_sequence(cp,content):
    message=NewMessage(role='user',content=content,timestamp=44.,message_uid='fresh',reasoning='kept even for user',observed=True)
    expected,mid=oracle(message)
    actual=cp.repo.append('root',message)
    assert (cp.sessions,cp.messages)==expected
    assert int(actual)==mid==20 and cp.sequence==20 and cp.commits==1


def test_submission_replay_returns_existing_row_without_another_commit(cp):
    message=NewMessage(role='user',content='once',timestamp=44.,message_uid='fresh',display_metadata={'submission_id':'submit-once'})
    expected,mid=oracle(message)
    first=cp.repo.append('root',message)
    before=copy.deepcopy(helpers.wire(cp))
    second=cp.repo.append('root',replace(message,content='retry cannot replace original',message_uid='different'))
    assert first==second==mid==20
    assert (cp.sessions,cp.messages)==expected
    assert helpers.wire(cp)==before and cp.commits==1


@pytest.mark.parametrize('native',[False,True])
def test_holder_guard_refuses_missing_or_foreign_lease(cp,native):
    lease=dict(conversation_id='root',holder='foreign',acquired_at=1.,expires_at=1e20)
    if native:cp.native_lease=lease | dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    before=copy.deepcopy(helpers.wire(cp))
    with pytest.raises(TurnLeaseLost):cp.repo.append('root',NewMessage(role='user',content='no'),turn_lease_holder='mine')
    assert helpers.wire(cp)==before and cp.commits==0


@pytest.mark.parametrize('native',[False,True])
def test_matching_expired_holder_renews_in_same_transcript_commit(cp,native):
    lease=dict(conversation_id='root',holder='mine',acquired_at=1.,expires_at=2.)
    if native:cp.native_lease=lease | dict(session_id='root')
    else:cp.workers['turn_leases']=[lease]
    cp.repo.append('root',NewMessage(role='user',content='with lease',timestamp=44.,message_uid='fresh'),turn_lease_holder='mine')
    renewed=cp.native_lease if native else cp.workers['turn_leases'][0]
    assert renewed['holder']=='mine' and renewed['expires_at']>2.
    assert cp.sequence==20 and cp.commits==1
    assert cp.revisions['workers']==5+int(not native)


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'bad'),(409,{'detail':{'reason':'stale_epoch'}})])
def test_append_unknown_outcome_never_replays(cp,status,payload):
    cp.reply=status,payload
    with pytest.raises(PersistenceError):cp.repo.append('root',NewMessage(role='user',content='uncertain',timestamp=44.,message_uid='fresh'))
    assert cp.commits==1
    assert len([p for p,b in cp.requests if p==helpers.PATH+'replace'])==1
