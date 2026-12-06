"""Review regressions: duplicate identity triggers, affinity and missing rows."""
import copy
from dataclasses import replace

import pytest

from persistence.core.errors import PruneRowStale,PruneRowUnresolved
from tests.persistence.aurora import test_transcript_prune_physical as h

cp=h.cp


def test_two_content_rewrites_keep_original_intermediate_twin_trigger_effects(cp):
    changes=[h.change('content'),replace(h.change('content'),replacement=replace(h.change('content').replacement,content='again'))]
    initial,expected,sequence,count,snapshots=h.oracle(changes)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    result=cp.repo.rewrite_pruned_rows('root',changes)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.rewritten==count and result.snapshots==snapshots


@pytest.mark.parametrize('value',['9007199254740993','  +9007199254740993  ','9223372036854775807','9223372036854775808','9007199254740993.0'])
def test_numeric_text_integer_affinity_keeps_exact_original_binding(cp,value):
    c=h.change('token');c=replace(c,replacement=replace(c.replacement,token_count=value))
    initial,expected,sequence,count,snapshots=h.oracle([c])
    cp.sessions,cp.messages=copy.deepcopy(initial)
    result=cp.repo.rewrite_pruned_rows('root',[c])
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.rewritten==count
    assert result.snapshots==snapshots


@pytest.mark.parametrize('kind',['empty','addressed','unaddressed','patch'])
def test_missing_session_keeps_prune_specific_original_outcome(cp,kind):
    cp.sessions[:]=[r for r in cp.sessions if r['id']!='root']
    cp.messages[:]=[r for r in cp.messages if r['session_id']!='root']
    changes=[] if kind in ('empty','patch') else [h.change()]
    if kind=='unaddressed':changes=[replace(changes[0],original=replace(changes[0].original,row_id=None))]
    expected={'addressed':PruneRowStale,'unaddressed':PruneRowUnresolved,'patch':ValueError}
    if kind=='empty':assert cp.repo.rewrite_pruned_rows('root',changes).rewritten==0
    else:
        with pytest.raises(expected[kind]):cp.repo.rewrite_pruned_rows('root',changes,model_config_patch={} if kind=='patch' else None)
    assert cp.commits==0
