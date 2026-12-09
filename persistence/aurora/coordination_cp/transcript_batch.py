"""Pure row-addressed batch repair over one original transcript cut per chunk.

The original serializers and outcome contracts are reused, never their SQL
callbacks. A chunk publishes only through the typed transcript/lease CAS.
"""
from __future__ import annotations

import copy

from session_rules.turns import TYPED_ASK, _DB_PERSISTED_MARKER, is_content_blank, message_uid_or_none

from ...conversation.messages import BatchAppendProgress, BatchAppendResult, RowUids


from persistence.conversation.transcript.identity import _fill_missing_tool_call_uids, _restore_row_identity
from persistence.conversation.message_rules import CANONICAL_ROW, DB_ROW_SNAPSHOT, RESTORED_FROM_STORE
from .transcript_edit import run
from .transcript_rows import affinity, guards, increment, insert, staged_identity, visible
from persistence.conversation.transcript import codec as row_codec, records as record_rules, repair as repair_rules, rows as row_rules


def logical(rows, role, uid):
    candidates=[r for r in rows if r['active']==1 and r['role']==role and r['message_uid']==uid] if uid is not None else []
    return max(candidates,key=lambda r:r['id'],default=None)


def addressed(rows, row_id, role):
    row=next((r for r in rows if r['id']==row_id),None)
    if row is None or row['role']!=role:return None
    if int(row['active'] or 0)==1 or row['display_identity'] is None:return row
    clones=[r for r in rows if r['active']==1 and r['role']==role and r['id']!=row_id
            and all(r[k]==row[k] for k in ('display_identity','timestamp',*repair_rules._REPAIR_COLUMNS))]
    return clones[0] if len(clones)==1 else row


def rewrite(state,sid,row,serialized):
    """Owned-column UPDATE, both source revision triggers and display repair."""
    old_identity=row['display_identity']
    peers=[r for r in state.messages if r['session_id']==sid and r is not row and visible(r)
           and old_identity is not None and r['display_identity']==old_identity]
    # SQL's typed-ask exception removes only this JSON key, preserving other
    # metadata. Use the exact raw JSON operation, not a parse/reserialize lens.
    from .json_extract import extract
    from .json_records import edit
    metadata=row['display_metadata']
    try:
        stale=(extract(metadata,TYPED_ASK,strict=True) is not None
               and row['content']!=serialized['content']
               and extract(serialized['display_metadata'] or '{}',TYPED_ASK,strict=True) is None)
    except (ValueError,TypeError):stale=False
    if stale:metadata=edit(metadata,removes=(TYPED_ASK,))
    old=dict(row)
    row.update({k:serialized[k] for k in repair_rules._OWNED_COLUMNS},display_metadata=metadata)
    affinity(row)
    # Both UPDATE OF triggers fire even if some assigned values are unchanged.
    state.sessions[sid]['transcript_revision']=increment(state.sessions[sid]['transcript_revision'],2)
    identity_columns=('role','content','timestamp','tool_call_id','tool_calls','tool_name','display_kind')
    if any(old[k]!=row[k] for k in identity_columns):
        row['display_identity']=row['display_order']=None
        if old_identity is not None:
            for peer in peers:peer['display_identity']=peer['display_order']=None
    if peers:
        order=min(r['id'] for r in peers)
        for peer in peers:peer.update(display_identity=old_identity,display_order=order)
    new_identity=serialized['display_identity']
    if not bool(row['active'] or row['compacted']):
        row.update(display_identity=new_identity,display_order=row['id']);return
    new_peers=[r for r in state.messages if r['session_id']==sid and r is not row and visible(r)
               and r['display_identity']==new_identity]
    order=min([row['id']]+[r['display_order'] if r['display_order'] is not None else r['id'] for r in new_peers])
    row.update(display_identity=new_identity,display_order=order)
    for peer in new_peers:peer['display_order']=order


def restored(msg,stored,serialize):
    from persistence.conversation.message_rules import _PERSIST_AFTER_ADMISSION_INTERRUPT
    return stored and not msg.get(_PERSIST_AFTER_ADMISSION_INTERRUPT) and repair_rules._same_as_stored(
        msg,stored,serialize,row_rules._encode_content,row_rules._decode_content)


def repair_existing(state,sid,msg,row,expected,serialize,decode):
    role=msg.get('role','unknown')
    rows=[r for r in state.messages if r['session_id']==sid]
    msg['_row_id']=row['id'];_fill_missing_tool_call_uids(row,msg)
    canonical=None;adopt=hand_back=False
    if isinstance(expected,str):
        adopt=repair_rules.transcript_row_snapshot(row)!=expected
        if not adopt:
            serialized=serialize(msg,float(row['timestamp']))
            if serialized['token_count'] is None:serialized['token_count']=row['token_count']
            if any(row[k]!=serialized[k] for k in repair_rules._OWNED_COLUMNS):rewrite(state,sid,row,serialized)
            hand_back=True
    elif role=='assistant' and is_content_blank(row_rules._decode_content(row['content'])):
        content=row_rules._encode_content(msg.get('content'))
        if content!=row['content']:
            old_identity=row['display_identity']
            row['content']=content;affinity(row)
            row['display_identity']=row['display_order']=None
            if old_identity is not None:
                for peer in rows:
                    if peer is not row and visible(peer) and peer['display_identity']==old_identity:
                        peer['display_identity']=peer['display_order']=None
        state.sessions[sid]['transcript_revision']=increment(state.sessions[sid]['transcript_revision'],1)
    elif role=='assistant':canonical=dict(content=row_rules._decode_content(row['content']),_content_only=True)
    if hand_back:
        missing={k:row[k] for k in repair_rules._LIVE_MISSING_METADATA if msg.get(k) is None}
        if any(v is not None for v in missing.values()):
            decoded=decode(row)
            canonical={k:decoded[k] for k in missing if k in decoded}|dict(_metadata_only=True)
    msg['timestamp']=row['timestamp'];_restore_row_identity(row,msg)
    msg[DB_ROW_SNAPSHOT]=repair_rules.transcript_row_snapshot(row)
    if adopt:canonical=decode(row)
    if canonical:msg[CANONICAL_ROW]=canonical
    else:msg.pop(CANONICAL_ROW,None)


def resolve(state,sid,items):
    rows=[r for r in state.messages if r['session_id']==sid]
    candidates={message_uid_or_none(m) for m in items if m.get(RESTORED_FROM_STORE) is True
                and not isinstance(m.get('_row_id'),int) and not isinstance(m.get(DB_ROW_SNAPSHOT),str)}
    durable={uid:[r for r in rows if r['active']==1 and r['message_uid']==uid] for uid in candidates if uid}
    serialize=lambda m,t:row_rules._serialized_message_row(None,sid,m,t)
    decode=lambda r:row_rules._decoded_repair_row(None,r)
    fresh=[]
    for msg in items:
        row_id=msg.get('_row_id');role=msg.get('role','unknown');expected=msg.get(DB_ROW_SNAPSHOT)
        row=addressed(rows,row_id,role) if isinstance(row_id,int) else (
            logical(rows,role,message_uid_or_none(msg)) if isinstance(expected,str) else None)
        if row is None:
            stored=durable.get(message_uid_or_none(msg) or '')
            if restored(msg,stored,serialize):
                msg[_DB_PERSISTED_MARKER]=True
            else:fresh.append(msg)
            continue
        repair_existing(state,sid,msg,row,expected,serialize,decode)
    count,tools=insert(state,sid,fresh)
    session=state.sessions[sid]
    if tools>0 or count>0:
        session['message_count']=increment(session['message_count'],count)
        if tools>0:session['tool_call_count']=increment(session['tool_call_count'],tools)
    for msg in items:
        if msg.get(RESTORED_FROM_STORE) and msg.get(_DB_PERSISTED_MARKER) and '_row_id' not in msg:
            row=logical(rows,msg['role'],message_uid_or_none(msg))
            msg.update(_row_id=row['id'],timestamp=row['timestamp'],**{DB_ROW_SNAPSHOT:repair_rules.transcript_row_snapshot(row)})
            _restore_row_identity(row,msg)
    return count


def append_batch(ctx,sid,messages,*,turn_lease_holder=None,chunk_rows=None,turn_lease_ttl_seconds=300.):
    ctx.require_writable()
    items=[record_rules._message_dict(m) for m in messages]
    chunks=[items]
    if chunk_rows is not None and len(items)>chunk_rows:
        index={}
        for msg in items:row_rules._stamp_tool_call_uids(msg,row_codec._parse_tool_calls(msg.get('tool_calls')),index)
        chunks=[items[start:start+chunk_rows] for start in range(0,len(items),chunk_rows)]
    # Preparation is host-side and stable across proven-conflict recomputation.
    # Do not pre-stamp repair rows: the current stored identity owns those rows.
    for msg in items:msg['_prepared_identity']=staged_identity(msg)
    committed=[]
    try:
        for chunk in chunks:
            if not chunk:continue
            def reduce(state):
                guards(state,sid,holder=turn_lease_holder,ttl=turn_lease_ttl_seconds)
                detached=copy.deepcopy(chunk)
                count=resolve(state,sid,detached)
                return record_rules._row_outcomes(detached,count),detached
            outcomes,detached=run(ctx,sid,reduce)
            committed.extend(outcomes)
            for msg,stored in zip(chunk,detached,strict=True):msg.update(stored)
    except BaseException as exc:
        plan=getattr(exc,'transcript_plan_result',None)
        if plan is not None:
            _,detached=plan
            for msg,planned in zip(chunk,detached,strict=True):
                for key in ('message_uid','_tool_call_uids','_tool_call_uid'):
                    if key in planned:msg[key]=planned[key]
            del exc.transcript_plan_result
        exc.batch_progress=BatchAppendProgress(outcomes=tuple(committed),uids=tuple(RowUids(
            message_uid=m.get('message_uid') or None,tool_call_uids=m.get('_tool_call_uids'),tool_call_uid=m.get('_tool_call_uid')) for m in items))
        raise
    return BatchAppendResult(outcomes=tuple(committed))
