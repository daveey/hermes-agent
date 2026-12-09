"""Concrete original-cell regressions found during bounded run60 review."""
import copy

import pytest

from persistence.conversation.messages import DelegationDelivery
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.conversation._store import messages,api_content,detached_results
from tests.persistence.aurora import test_transcript_addressed_edits as helpers

cp=helpers.cp
base_cp=helpers.base_cp
database=helpers.database
rows=helpers.rows
holder=helpers.holder


def test_metadata_nul_termination_preserves_reactions(cp):
    raw='{"reactions":[{"emoji":"yes"}],"keep":7}\x00garbage'
    with database() as conn:
        conn.execute('UPDATE messages SET display_metadata=? WHERE id=2',(raw,))
        initial=rows(conn)
        messages.set_user_message_content(holder(conn),'root',2,'new',{'added':1})
        expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    assert cp.repo.set_user_message_content('root',2,'new',{'added':1})
    assert (cp.sessions,cp.messages)==expected


@pytest.mark.parametrize('latest',[False,True])
def test_numeric_api_content_comparison_receives_text_affinity(cp,latest):
    with database() as conn:
        conn.execute("UPDATE messages SET content='123' WHERE id=2")
        initial=rows(conn)
        fn=api_content.set_latest_user_api_content if latest else api_content.set_message_api_content
        args=('root',123,'api') if latest else ('root',2,123,'api')
        expected_result=fn(holder(conn),*args);expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    fn=cp.repo.set_latest_user_api_content if latest else cp.repo.set_message_api_content
    assert fn(*args)==bool(expected_result)
    assert (cp.sessions,cp.messages)==expected


@pytest.mark.parametrize('completion',[False,True])
def test_detached_dedupe_reads_original_json_blob(cp,completion):
    metadata=b'{"completion_admission":"unit"}' if completion else b'{"delegation_id":"unit"}'
    with database() as conn:
        conn.execute("UPDATE messages SET display_metadata=?,display_kind='hidden' WHERE id=1",(metadata,))
        initial=rows(conn)
        h=holder(conn);h._TRANSCRIPT_WRITE_PATIENCE_S=1.
        h._execute_write=lambda fn,**kw:fn(conn)
        if completion:expected_id=detached_results.append_completion_note(h,'root','unit','result','note',{})
        else:expected_id=detached_results.append_delegation_delivery(h,'root','result',{'delegation_id':'unit'})
        expected=rows(conn)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    try:
        if completion:result=cp.repo.append_completion_note('root','unit','result','note',{})
        else:result=cp.repo.append_delegation_delivery('root',DelegationDelivery('result',{'delegation_id':'unit'}))
    except (PersistenceError,TypeError) as exc:result=type(exc).__name__
    assert result==expected_id
    assert (cp.sessions,cp.messages)==expected
