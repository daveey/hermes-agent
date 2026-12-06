"""Prune resolution, ordered edits and original display/sidecar custody."""
import copy
from dataclasses import replace

import pytest

from persistence.conversation.messages import HeldMessage, NewMessage, PrunedRowChange
from persistence.sqlite.conversation._store.transcript_repair import transcript_row_snapshot
from tests.persistence.aurora import test_transcript_prune_physical as h

cp=h.cp


def assistant(address,kind):
    calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{}'}},)
    before=NewMessage('assistant','answer',tool_calls=calls,message_uid='assistant',reasoning='reason')
    held=HeldMessage('assistant','answer',row_id=1 if address=='row' else None,tool_calls=calls,persisted=True)
    updates={
        'content':dict(content='pruned'),
        'arguments':dict(tool_calls=({'id':'call','type':'function','function':{'name':'x','arguments':'{"new":1}'}},)),
        'reasoning':dict(reasoning='changed',reasoning_content='raw',reasoning_details=[{'opaque':1}]),
        'checkpoint':dict(codex_reasoning_items=[{'type':'compaction','encrypted_content':'new'}],codex_message_items=[{'opaque':2}]),
        'metadata':dict(display_metadata={'opaque':'\x00🌊'}),
    }[kind]
    return PrunedRowChange(original=held,before=before,replacement=replace(before,**updates))


@pytest.mark.parametrize('address',['row','calls'])
@pytest.mark.parametrize('kind',['content','arguments','reasoning','checkpoint','metadata'])
def test_assistant_resolution_and_all_sidecars_match_original(cp,address,kind):
    changes=[assistant(address,kind)]
    initial,expected,sequence,count,snapshots=h.oracle(changes)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    result=cp.repo.rewrite_pruned_rows('root',changes)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.rewritten==count and result.snapshots==snapshots


def test_ordered_duplicate_address_retains_intermediate_twin_and_snapshot(cp):
    changes=[h.change('api'),h.change('content')]
    initial,expected,sequence,count,snapshots=h.oracle(changes)
    cp.sessions,cp.messages=copy.deepcopy(initial)
    result=cp.repo.rewrite_pruned_rows('root',changes)
    assert (cp.sessions,cp.messages)==expected
    assert cp.sequence==sequence and result.rewritten==count and result.snapshots==snapshots


def test_second_prune_uses_acknowledged_new_snapshot(cp):
    h.initialize(cp);first=h.change()
    ack=cp.repo.rewrite_pruned_rows('root',[first])
    second=PrunedRowChange(original=replace(first.original,content='pruned',db_row_snapshot=ack.snapshots[0]),
        before=first.replacement,replacement=replace(first.replacement,content='twice'))
    result=cp.repo.rewrite_pruned_rows('root',[second])
    row=next(r for r in cp.messages if r['id']==2)
    assert row['content']=='twice' and cp.sequence==21 and result.rewritten==1
    assert result.snapshots==(transcript_row_snapshot(row),)


def test_content_fallback_is_not_tool_id_fallback(cp):
    before=NewMessage('assistant','answer',message_uid='assistant',reasoning='reason')
    held=HeldMessage('assistant','answer',persisted=True)
    changes=[PrunedRowChange(original=held,before=before,replacement=replace(before,content='pruned'))]
    # Stored tool calls participate in the payload compare, even though role/text
    # alone resolve the candidate. Missing call sidecars are a stale generation.
    h.initialize(cp)
    from persistence.core.errors import PruneRowStale
    with pytest.raises(PruneRowStale):cp.repo.rewrite_pruned_rows('root',changes)
    assert cp.commits==0


def test_display_peers_keep_exact_previous_slots(cp):
    h.initialize(cp)
    twin=copy.deepcopy(cp.messages[1]);twin.update(id=8,active=0,compacted=1,display_order=77)
    cp.messages.append(twin);cp.messages.sort(key=lambda r:r['id'])
    cp.messages[1]['display_order']=55
    result=cp.repo.rewrite_pruned_rows('root',[h.change()])
    assert result.rewritten==1
    assert next(r for r in cp.messages if r['id']==2)['display_order']==55
    assert next(r for r in cp.messages if r['id']==8)['display_order']==77
    assert next(r for r in cp.messages if r['id']==20)['display_order']==55
