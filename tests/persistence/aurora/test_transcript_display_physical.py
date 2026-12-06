"""Indexed display GETs retain their original atomic repair boundary."""
import copy
from dataclasses import replace

import pytest

from persistence.aurora._messages import AuroraMessages
from persistence.conversation.messages import TranscriptRead, TranscriptView
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_transcript_replace_physical as helpers
from tests.persistence.aurora import test_transcript_reads_physical as reads

cp=helpers.cp
loopback_only=helpers.loopback_only


@pytest.mark.parametrize('readonly',[False,True])
@pytest.mark.parametrize('kind',reads.KINDS)
@pytest.mark.parametrize('page',[(None,0,False),(1,0,False),(1,1,True),(0,0,False),(-1,0,False),(-2,-1,True)])
def test_public_single_segment_display_matches_original_and_repairs_only_writable(cp,readonly,kind,page):
    reads.configure(cp,kind)
    req=TranscriptRead(view=TranscriptView.DISPLAY,limit=page[0],offset=page[1],latest=page[2])
    conn,original=reads.original(cp,read_only=readonly)
    try:
        expected=original.read_transcript('root',req)
        after=[dict(row) for row in conn.execute('SELECT * FROM messages ORDER BY id')]
    finally:conn.close()
    before_sessions=copy.deepcopy(cp.sessions)
    before=copy.deepcopy(helpers.wire(cp))
    result=AuroraMessages(replace(cp.ctx,read_only=readonly)).read_transcript('root',req)
    assert result==expected
    assert cp.messages==after
    assert cp.sequence==19
    assert cp.workers==before['workers'] and cp.native_lease==before['native_lease']
    assert cp.sessions==before_sessions
    assert cp.commits==int(not readonly and kind not in ('empty','indexed'))
    if readonly:assert len(cp.requests)==2


@pytest.mark.parametrize('status,payload',[(0,{}),(500,{}),(200,b'bad'),(409,{'detail':{'reason':'storage_unavailable'}})])
def test_unknown_display_repair_never_replays_or_returns_prepared_page(cp,status,payload):
    reads.configure(cp,'normal')
    cp.reply=status,payload
    result=None
    try:result=cp.repo.read_transcript('root',TranscriptRead(view=TranscriptView.DISPLAY))
    except PersistenceError as exc:result=exc
    assert isinstance(result,PersistenceError)
    assert cp.commits==1
    assert [p for p,b in cp.requests].count(helpers.PATH+'replace')==1
    assert [p for p,b in cp.requests].count(helpers.PATH+'read')==1


@pytest.mark.parametrize('timestamp',[None,42.])
def test_indexed_tool_copy_null_timestamp_is_not_sql_equal(cp,timestamp):
    reads.configure(cp,'indexed')
    cp.messages[0].update(role='tool',message_uid='shared',timestamp=timestamp,active=0,compacted=1)
    cp.messages[1].update(role='tool',message_uid='shared',timestamp=timestamp,active=1,compacted=0)
    req=TranscriptRead(view=TranscriptView.DISPLAY)
    conn,original=reads.original(cp)
    try:expected=original.read_transcript('root',req)
    finally:conn.close()
    assert cp.repo.read_transcript('root',req)==expected
    assert cp.commits==0


def test_display_repair_retains_worker_and_native_lease_domains(cp):
    reads.configure(cp,'normal')
    cp.workers['turn_leases']=[dict(conversation_id='root',holder='opaque-owned',acquired_at=1.,expires_at=1e20)]
    cp.native_lease=dict(session_id='root',conversation_id='root',holder='opaque-native',acquired_at=1.,expires_at=1e20)
    before=copy.deepcopy((cp.workers,cp.native_lease,cp.sessions,cp.sequence))
    cp.repo.read_transcript('root',TranscriptRead(view=TranscriptView.DISPLAY))
    assert (cp.workers,cp.native_lease,cp.sessions,cp.sequence)==before
    assert cp.revisions==dict(metadata=2,authority=4,ledger=4,workers=5)
    assert cp.commits==1


def test_only_proven_display_revision_conflict_recomputes(cp):
    reads.configure(cp,'normal')
    cp.conflicts=1
    cp.repo.read_transcript('root',TranscriptRead(view=TranscriptView.DISPLAY))
    writes=[body for path,body in cp.requests if path==helpers.PATH+'replace']
    assert len(writes)==2 and cp.commits==1
    assert writes[1]['expected_revisions']['authority']==writes[0]['expected_revisions']['authority']+1
