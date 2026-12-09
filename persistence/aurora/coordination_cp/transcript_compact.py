"""Physical compaction over a detached, typed CP transcript cut.

Only the host wrapper stages random identities. The reducer uses original pure
serializers/coverage predicates, never a SQL callback or a connection emulator.
The CP edit endpoint must authorize atomic model_config updates before wiring
this consumer for patches (the original three-counter endpoint does not).
"""
from __future__ import annotations

import copy
import json
from collections import Counter

from ...conversation.messages import CompactionResult
from ...core.errors import CompressionInProgress, HeldRowRewritten
from persistence.conversation.transcript.records import _held_dict, _message_dict, _stamp


from persistence.conversation.transcript.codec import _parse_tool_calls, _tool_calls_len
from persistence.conversation.message_rules import coerce_epoch, stamp_message_uid
from persistence.conversation.model_config import _parse_model_config
from .transcript_edit import run
from .transcript_rows import insert, reindex_after_removal, visible
from persistence.conversation.transcript import coverage as coverage_rules, rows as row_rules
from persistence.conversation.transcript import codec as row_rules_neutral_codec


def _identity(message, *, stored=False):
    return row_rules._row_identity(message['role'],
        row_rules._decode_content(message['content']) if stored else message.get('content'),
        message.get('tool_call_id'), _parse_tool_calls(message.get('tool_calls')))


def _resolve_carried(active, messages):
    if not messages:return []
    by_id={row['id']:_identity(row,stored=True) for row in active}
    by_key={}
    for row in active:
        timestamp=coerce_epoch(row['timestamp'],field='message timestamp')
        if timestamp is not None:by_key.setdefault((*by_id[row['id']],timestamp),[]).append(row['id'])
    resolved=[]
    for message in messages:
        identity=_identity(message); rid=message.get('_row_id')
        if type(rid) is int and rid>0 and by_id.get(rid)==identity:resolved.append(rid);continue
        timestamp=coerce_epoch(message.get('timestamp'),field='message timestamp')
        matches=by_key.get((*identity,timestamp),[]) if timestamp is not None else []
        if len(matches)==1:resolved.extend(matches)
    return list(dict.fromkeys(resolved))


def _retired(active, message, watermark):
    matches=[];role=str(message.get('role') or '')
    for row in active:
        if row['role']!=role or (watermark is not None and row['id']>int(watermark)):continue
        content=row_rules_neutral_codec._loaded_view_content(role,row_rules._decode_content(row['content']))
        calls=_parse_tool_calls(row['tool_calls']) or []
        ids=[call.get('id') for call in calls if isinstance(call,dict)] if isinstance(calls,list) else []
        if ((content or None)==(message.get('content') or None)
                and (row['tool_call_id'] or None)==(message.get('tool_call_id') or None)
                and ids==list(message.get('tool_call_ids') or ())):matches.append(row['id'])
    return matches


def _merged_run(active,message,watermark):
    from session_rules.turns import MERGED_DURABLE_ROWS, OWN_ROW, RETIRED_DURABLE_ROWS
    from persistence.conversation.message_rules import strip_leading_message_timestamps
    content,width=message.get('content'),message.get(MERGED_DURABLE_ROWS)
    if message.get('role')!='user' or not isinstance(content,str) or type(width) is not int or width<2:return []
    content,_=strip_leading_message_timestamps(content)
    retired=set()
    for item in message.get(RETIRED_DURABLE_ROWS) or ():
        if item.get(OWN_ROW):continue
        matches=_retired(active,item,watermark)
        if len(matches)!=1:return None
        retired.update(matches)
    rows=[r for r in active if r['id'] not in retired and (watermark is None or r['id']<=int(watermark))]
    runs=[]
    for start in range(len(rows)):
        merged=''
        for end in range(start,len(rows)):
            row=rows[end];part=row_rules_neutral_codec._loaded_view_content(row['role'],row_rules._decode_content(row['content']))
            if row['role']!='user' or not isinstance(part,str):break
            merged=f'{merged}\n\n{part}' if merged and part else (merged or part)
            if not content.startswith(merged):break
            if end-start+1==width:
                if merged==content:runs.append([r['id'] for r in rows[start:end+1]])
                break
    return None if len(runs)>1 else (runs[0] if runs else [])


def _proved(active,covered,unresolved,watermark):
    from session_rules.turns import _DB_PERSISTED_MARKER, MERGED_DURABLE_ROWS, OWN_ROW, RETIRED_DURABLE_ROWS, RETIRED_ROW
    from persistence.conversation.message_rules import ABSORBED_ROW_IDS
    if covered is None:return None
    proved=[int(rid) for rid in covered if isinstance(rid,int) and rid>0];merged_away=set()
    for message in unresolved:
        if message.get(RETIRED_ROW):
            matches=_retired(active,message,watermark)
            if len(matches)!=1:return None
            proved.extend(matches)
            if not message.get(OWN_ROW):merged_away.update(matches)
            continue
        if any(isinstance(r,dict) and r.get(OWN_ROW) for r in message.get(RETIRED_DURABLE_ROWS) or ()):continue
        run=_merged_run(active,message,watermark)
        if message.get(MERGED_DURABLE_ROWS) and not run:return None
        matches=[]
        if not run and isinstance(message.get('content'),str):
            stored=row_rules._encode_content(row_rules_neutral_codec._loaded_view_content(message['role'],message['content']))
            matches=[r['id'] for r in active if r['role']==message.get('role') and r['content']==stored]
        if len(matches)>1 or (message.get(_DB_PERSISTED_MARKER) and len(matches)!=1 and not run):return None
        # A stamped merged run that could not be resolved already returned
        # above. Unstamped messages always produce an empty run, never None.
        assert run is not None
        proved.extend(matches or run)
        merged_away.update(set(run[1:])-set(message.get(ABSORBED_ROW_IDS) or ()))
    return list(dict.fromkeys(proved)),merged_away


def _carried_tail(active,tail,items):
    if not tail or not items:return {},set()
    by_row,by_uid=coverage_rules._index_held_dicts(None,items)
    rows=[r for r in active if r['id'] in set(tail)];carried={}
    for row in rows:
        index=coverage_rules._claim_stored_copy(None,row,items,by_row,by_uid,set(carried.values()))
        if index is not None:carried[row['id']]=index
    named_uids={*by_uid,*(named[2] for named in by_row.values() if named[2] is not None)}
    wanted={r['message_uid'] for r in rows if r['message_uid'] in named_uids}
    outside={r['message_uid'] for r in active if r['id'] not in set(tail) and r['message_uid'] in wanted}
    counts=Counter(r['message_uid'] for r in rows if r['message_uid']);weak=set()
    for row in rows:
        rid,uid=row['id'],row['message_uid'] or None
        if rid in carried or uid is None or counts[uid]!=1 or uid in outside:continue
        index=coverage_rules._rewritten_carry(None,row,uid,items,by_row,by_uid,set(carried.values()))
        if index is not None:carried[rid]=index;weak.add(rid)
    return carried,weak


def _held_mismatch(target,held):
    from .transcript_prune import held_ids
    return bool(held_ids(target,held))


def _reconcile(state,sid):
    first={};uids={}
    for row in sorted(state.messages,key=lambda r:r['id']):
        if row['session_id']!=sid or not visible(row):continue
        identity=row_rules._fold_summary_carrier(row,row_rules._display_identity(row_rules._display_dedupe_key(None,row)),uids)
        kept=row['display_order'] if row['display_identity']==identity else None
        order=first.setdefault(identity,row['id'] if kept is None else kept)
        row.update(display_order=order,display_identity=identity)


def compact(ctx,sid,replacement,*,watermark=None,carried_tail_count=0,lock_holder=None,
            model_config_patch=None,carried=(),coverage=None,held_for_cas=None):
    """Public compact contract, published through one four-clock/cut CAS."""
    items=[_message_dict(m) for m in replacement]
    # Batch identities (including tool/result pairing) are staged once, so a
    # proven revision conflict recomputes without introducing another identity.
    index={}
    for msg in items:
        stamp_message_uid(msg)
        row_rules._stamp_tool_call_uids(msg,_parse_tool_calls(msg.get('tool_calls')),index)
        msg['_prepared_identity']={k:copy.deepcopy(msg[k]) for k in ('message_uid','_tool_call_uids','_tool_call_uid') if k in msg}
    mark=None if watermark is None else int(watermark.last_active or 0)
    carries=[_held_dict(m) for m in carried]
    covered=None if coverage is None else [int(i) for i in coverage.covered_ids]
    unresolved=[] if coverage is None else [_held_dict(m) for m in coverage.unresolved]
    held=[] if held_for_cas is None else [_held_dict(m) for m in held_for_cas]
    patch=None if model_config_patch is None else copy.deepcopy(dict(model_config_patch))
    def reduce(state):
        if lock_holder is not None:
            lock=next((r for r in state.workers['compression_locks'] if r['session_id']==sid),None)
            if lock is None or lock['holder']!=lock_holder or float(lock['expires_at'])<=state.now:
                raise CompressionInProgress(sid,f'Compression lease for {sid!r} lost before commit; refusing to publish a stale compaction')
        session=state.sessions[sid]
        config=None
        if patch is not None:
            config=_parse_model_config(session['model_config'])
            for key,value in patch.items():
                if value is None:config.pop(key,None)
                else:config[key]=value
            config=json.dumps(config) if config else None
        target=sorted((r for r in state.messages if r['session_id']==sid),key=lambda r:r['id'])
        if held and _held_mismatch(target,held):
            raise HeldRowRewritten(sid,f'a held row of session {sid} was rewritten in place before the commit')
        live=[r for r in target if r['active']==1];batch=copy.deepcopy(items)
        proved=_proved(live,covered,unresolved,mark)
        carried_ids=_resolve_carried(live,carries)
        seen=set()
        if proved is None:
            tail=[r['id'] for r in live if mark is not None and r['id']>mark]
        else:
            seen=set(proved[0])|set(carried_ids)
            tail=[r['id'] for r in live if r['id'] not in seen]
        claims,weak=_carried_tail(live,tail,batch)
        clones=[r for r in live if r['id'] in tail and r['id'] not in claims]
        tail_below=carried_tail_count-coverage_rules._carried_tail_slots(claims,len(batch),carried_tail_count)
        rewind=list(carried_ids)
        if tail_below>0:
            if proved is not None:
                rewind+=coverage_rules._tail_originals([r['id'] for r in live if r['id'] in seen],tail_below,proved[1])
            else:
                below=[r['id'] for r in live if mark is None or r['id']<=mark]
                width=int(tail_below)+coverage_rules._uncounted_merged_rows(batch[-int(carried_tail_count):])
                rewind+=list(reversed(below))[:width]
        rewind+= [rid for rid in tail if rid not in weak]
        rewind=set(rewind)
        # Source UPDATE of rewind ids includes inactive rows as well.
        for row in target:
            if row['id'] in rewind:
                was=visible(row);row.update(active=0,compacted=0)
                if was:reindex_after_removal(state,sid,row['display_identity'])
        for row in live:
            if row['active']==1:row.update(active=0,compacted=1)
        inserted,tools=insert(state,sid,batch)
        for source in clones:
            row=copy.deepcopy(source);state.sequence+=1
            row.update(id=state.sequence,active=1,compacted=0,display_order=None)
            peers=[r['display_order'] for r in state.messages if r['session_id']==sid and visible(r)
                   and r['display_identity']==row['display_identity'] and r['display_order'] is not None]
            row['display_order']=min(peers) if peers else row['id']
            state.messages.append(row)
            inserted+=1;tools+=_tool_calls_len(row['tool_calls'])
        _reconcile(state,sid)
        session.update(message_count=inserted,tool_call_count=tools)
        if patch is not None:session['model_config']=config
        return CompactionResult(active_count=inserted,rows=tuple(_stamp(m,{}) for m in batch))
    return run(ctx,sid,reduce)
