"""Prompt/page/count consumers preserve original indexed and legacy predicates."""
from dataclasses import replace

import pytest

from persistence.core.errors import PersistenceError
from persistence.aurora._messages import AuroraMessages
from tests.persistence.aurora import test_transcript_reads_physical as helpers

cp=helpers.cp
loopback_only=helpers.loopback_only


@pytest.mark.parametrize('kind',helpers.KINDS)
@pytest.mark.parametrize('after,limit',[(0,1),(0,100),(3,1),(7,100),(999,2)])
def test_public_timeline_matches_original_without_index_writes(cp,kind,after,limit):
    helpers.configure(cp,kind)
    conn,repo=helpers.original(cp)
    try:expected=repo.read_session_timeline('root',limit=limit,after_row_id=after)
    finally:conn.close()
    assert cp.repo.read_session_timeline('root',limit=limit,after_row_id=after)==expected
    assert len(cp.requests)==2 and cp.commits==0


@pytest.mark.parametrize('kind',helpers.KINDS)
@pytest.mark.parametrize('row_id,limit',[(3,1),(3,100),(3,0),(7,1),(12,10),(999,10)])
def test_public_prompt_page_matches_original_without_index_writes(cp,kind,row_id,limit):
    helpers.configure(cp,kind)
    conn,repo=helpers.original(cp)
    try:expected=repo.read_prompt_page('root',row_id,limit=limit)
    finally:conn.close()
    assert AuroraMessages(replace(cp.ctx,read_only=True)).read_prompt_page('root',row_id,limit=limit)==expected
    assert len(cp.requests)==2 and cp.commits==0


def test_zero_timeline_with_pending_rows_is_typed_refusal_not_false_empty(cp):
    helpers.configure(cp,'normal')
    conn,repo=helpers.original(cp)
    try:
        with pytest.raises(IndexError):repo.read_session_timeline('root',limit=0)
    finally:conn.close()
    result=None
    try:result=cp.repo.read_session_timeline('root',limit=0)
    except PersistenceError as exc:result=exc
    assert isinstance(result,PersistenceError)
    assert cp.commits==0
