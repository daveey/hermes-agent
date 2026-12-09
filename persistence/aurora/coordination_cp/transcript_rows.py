"""Pure physical transcript replacement and original trigger effects.

Reuse the public backend's serialization/identity contracts, not its SQL
transaction callbacks. No connection object is constructed or accepted here.
"""
from __future__ import annotations

import copy
import json

from ...conversation.messages import ReplaceMode, ReplaceResult, RowStamp
from ...core.errors import CompressionClosed, CompressionInProgress, TurnLeaseLost
from ...core.identity import MessageId
from persistence.conversation.transcript.records import _message_dict

from persistence.conversation.transcript.codec import _MESSAGE_WRITE_COLUMNS, _coerce_timestamp, _parse_tool_calls, _tool_calls_count, _tool_calls_len
from persistence.conversation.message_rules import stamp_message_uid
from persistence.conversation.transcript.repair import transcript_row_snapshot
from .session_records import SessionRecords
from .transcript_edit import run
from persistence.conversation import continuation as continuation_rules
from persistence.conversation.transcript import rows as row_rules
from persistence.conversation import message_rules


def turn_key(state, sid):
    current=state.sessions[sid]; seen={sid}
    while current:
        parent_id=current['parent_session_id']
        if not parent_id or parent_id in seen or continuation_rules._is_explicit_fork_child_row(None,current,include_reset=True):break
        parent=state.sessions.get(parent_id)
        if parent is None or parent['end_reason']!='compression':break
        seen.add(parent_id);current=parent
    return current['id']


def guards(state,sid,*,reject=False,holder=None,ttl=300.,reject_compression=True):
    from persistence.conversation.continuation import _ended_by_compression
    if reject and reject_compression:
        for lease in list(state.workers['compression_locks']):
            if lease['session_id']!=sid:continue
            if lease['expires_at']<=state.now or lease['holder'] in state.dead:
                state.workers['compression_locks'].remove(lease)
            else:raise CompressionInProgress(sid)
    key=turn_key(state,sid)
    leases=[r for r in state.workers['turn_leases'] if r['conversation_id']==key]
    native=state.native_lease
    if native is not None:leases.append(native)
    if holder:
        if (native is not None and native['holder']!=holder
                and (native['expires_at']<=state.now or native['holder'] in state.dead)
                and any(r['holder']==holder for r in leases if r is not native)):
            state.native_lease=native=None
        # A native remote lease takes precedence; imported precreation leases
        # remain relevant only until the real remote session owns its lease.
        lease=native if native is not None else next(iter(leases),None)
        if lease is None or lease['holder']!=holder:raise TurnLeaseLost(sid)
        if lease['expires_at']<=state.now:lease['expires_at']=state.now+max(.1,float(ttl))
    elif reject:
        for lease in leases:
            if lease['expires_at']>state.now and lease['holder'] not in state.dead:raise TurnLeaseLost(sid)
            if lease is native:state.native_lease=None
            else:state.workers['turn_leases'].remove(lease)
    if _ended_by_compression(state.sessions[sid]):
        rows=SessionRecords.__new__(SessionRecords);rows.rows=state.sessions
        lineage=rows.lineage(sid)
        raise CompressionClosed(sid,lineage[-1] if lineage else sid)


def visible(row):
    return row['active']==1 or row['compacted']==1


def reindex_after_removal(state,sid,identity):
    if identity is None:return
    peers=[r for r in state.messages if r['session_id']==sid and visible(r) and r['display_identity']==identity]
    order=min((r['id'] for r in peers),default=None)
    for row in peers:row['display_order']=order


def remove(state,row,*,archive=False):
    was=visible(row)
    if archive:row['active']=0
    else:state.messages.remove(row)
    if was and (not archive or not visible(row)):
        reindex_after_removal(state,row['session_id'],row['display_identity'])


def affinity(row):
    # Values entering through NewMessage have the typed public shapes; INTEGER
    # token counts and TEXT provider ids still receive the source affinity.
    from .subagent_rows import text_affinity, real_affinity
    import math
    for key in row:
        value=row[key]
        if key in ('id','token_count','observed','_compressed_summary','active','compacted','display_order'):
            # INTEGER-affinity integer text is parsed without a binary64 hop.
            # Real/exponent syntax still follows the original numeric affinity.
            import re
            stripped=value.strip(' \t\n\r\v\f') if type(value) is str else None
            integer=int(stripped) if stripped is not None and re.fullmatch(r'[+-]?[0-9]+',stripped) else None
            value=integer if integer is not None and -(2**63)<=integer<2**63 else real_affinity(value)
            if isinstance(value,bool):value=int(value)
            if type(value) is float and math.isfinite(value) and value.is_integer() and -(2**63)<=value<2**63:value=int(value)
            row[key]=value
        elif key=='timestamp':
            if type(value) in (int,float):row[key]=float(value)
        elif key!='display_identity':
            row[key]=None if type(value) is float and math.isnan(value) else text_affinity(value)
    return row


def increment(value,amount):
    """Original SQLite addition followed by INTEGER-column affinity."""
    from .subagent_rows import numeric
    if value is None:return None
    if type(value) is bytes:value=value.decode('latin1')
    if type(value) is str:value=numeric(value)
    result=value+amount
    if type(result) is int and not -(2**63)<=result<2**63:result=float(value)+float(amount)
    if type(result) is float and result.is_integer() and -(2**63)<result<2**63:return int(result)
    return result


def insert(state,sid,items,*,keep_reasoning=False,prune_checkpoints=True):
    now=state.now; index={}; added=[]; tool_count=0
    for msg in items:
        calls=_parse_tool_calls(msg.get('tool_calls'))
        timestamp=_coerce_timestamp(msg.get('timestamp'),now)
        # Random identity is prepared by the public wrapper, outside the pure
        # reducer. Kept prefix rows never acquire a newly minted identity.
        msg.update(msg.get('_prepared_identity', {}))
        row_rules._stamp_tool_call_uids(msg,calls,index)
        values=row_rules._message_row_params(None,sid,msg.get('role','unknown'),msg,calls,timestamp,
                                           keep_reasoning=keep_reasoning or msg.get('role')=='assistant')
        state.sequence+=1
        row=affinity(dict(zip(_MESSAGE_WRITE_COLUMNS,values,strict=True)) | dict(id=state.sequence,compacted=0,display_order=None))
        peers=[r['display_order'] for r in state.messages if r['session_id']==sid and visible(r)
               and r['display_identity']==row['display_identity'] and r['display_order'] is not None]
        row['display_order']=min(peers) if peers else row['id']
        state.messages.append(row);added.append(row)
        msg.update(_row_id=row['id'],timestamp=timestamp)
        tool_count+=_tool_calls_count(calls)
        now=max(now,timestamp)+1e-6
    carrier=message_rules._newest_checkpoint_carrier(items,'codex_reasoning_items') if prune_checkpoints else -1
    if carrier>=0:
        carrier_id=items[carrier]['_row_id']
        for row in state.messages:
            raw=row['codex_reasoning_items']
            if row['session_id']!=sid or row['active']!=1 or row['role']!='assistant' or row['id']>=carrier_id or not isinstance(raw,str):continue
            try:parsed=json.loads(raw)
            except (ValueError,TypeError):continue
            if isinstance(parsed,list) and any(message_rules._is_checkpoint_item(item) for item in parsed):
                row['codex_reasoning_items']=row_rules._reasoning_json_text([item for item in parsed if not message_rules._is_checkpoint_item(item)])
                state.sessions[sid]['transcript_revision']=increment(state.sessions[sid]['transcript_revision'],1)
    for msg,row in zip(items,added,strict=True):msg[message_rules.DB_ROW_SNAPSHOT]=transcript_row_snapshot(row)
    return len(added),tool_count


def replace_rows(state,sid,messages,mode,*,reject=False):
    guards(state,sid,reject=reject)
    items=copy.deepcopy(messages);kept=tools=0
    target=[r for r in state.messages if r['session_id']==sid]
    if mode is ReplaceMode.ARCHIVE_DROPPED:
        live=[r for r in target if r['active']==1]
        for row,msg in zip(live,items):
            role=msg.get('role','unknown')
            identity=row_rules._row_identity(role,msg.get('content'),msg.get('tool_call_id'),_parse_tool_calls(msg.get('tool_calls')))
            if identity!=row_rules._row_identity(row['role'],row_rules._decode_content(row['content']),row['tool_call_id'],_parse_tool_calls(row['tool_calls'])):break
            msg['_row_id']=row['id']
            if row['message_uid']:msg['message_uid']=row['message_uid']
            kept+=1;tools+=_tool_calls_len(row['tool_calls'],scalar=1)
        for row in live[kept:]:remove(state,row,archive=True)
    else:
        for row in target:
            if mode is not ReplaceMode.PRESERVE_EXISTING_ARCHIVE or row['active']==1:remove(state,row)
    count,new_tools=insert(state,sid,items[kept:])
    state.sessions[sid].update(message_count=kept+count,tool_call_count=tools+new_tools)
    by_id={r['id']:r for r in state.messages}
    stamps=[]
    for msg in items:
        row=by_id[msg['_row_id']]
        stamps.append(RowStamp(id=MessageId(row['id']),timestamp=float(msg.get('timestamp',row['timestamp'])),
            db_row_snapshot=msg.get(message_rules.DB_ROW_SNAPSHOT),message_uid=msg.get('message_uid') or row['message_uid'] or '',
            tool_call_uids=msg.get('_tool_call_uids'),tool_call_uid=msg.get('_tool_call_uid')))
    return ReplaceResult(rows=tuple(stamps))


def staged_identity(msg):
    staged=copy.deepcopy(msg)
    stamp_message_uid(staged)
    row_rules._stamp_tool_call_uids(staged,_parse_tool_calls(staged.get('tool_calls')),{})
    return {key:staged[key] for key in ('message_uid','_tool_call_uids','_tool_call_uid') if key in staged}


def append(ctx,sid,message,*,turn_lease_holder=None,turn_lease_ttl_seconds=300.):
    from .json_extract import extract
    from persistence.conversation.transcript.ingress import submission_id_of
    msg=_message_dict(message)
    for key in ('_row_id',message_rules.DB_ROW_SNAPSHOT,'_absorbed_message_uids','_tool_call_uids','_tool_call_uid','data_use'):
        msg.pop(key,None)
    msg['_prepared_identity']=staged_identity(msg)
    submission=submission_id_of(message.role,message.display_metadata)
    def reduce(state):
        guards(state,sid,holder=turn_lease_holder,ttl=turn_lease_ttl_seconds)
        if submission:
            for row in state.messages:
                if row['session_id']!=sid or row['role']!='user' or row['active']!=1:continue
                try:found=extract(row['display_metadata'],'submission_id',strict=True)
                except (ValueError,TypeError):continue
                if found==submission:return MessageId(row['id'])
        items=[copy.deepcopy(msg)]
        count,tools=insert(state,sid,items,keep_reasoning=True,prune_checkpoints=False)
        session=state.sessions[sid]
        session['message_count']=increment(session['message_count'],count)
        if tools:session['tool_call_count']=increment(session['tool_call_count'],tools)
        return MessageId(items[0]['_row_id'])
    return run(ctx,sid,reduce)


def replace(ctx,sid,messages,mode,*,reject_active_turn_lease=False):
    items=[_message_dict(m) for m in messages]
    for msg in items:
        msg.pop(message_rules.DB_ROW_SNAPSHOT,None)
        msg['_prepared_identity']=staged_identity(msg)
    return run(ctx,sid,lambda state:replace_rows(state,sid,items,mode,reject=reject_active_turn_lease))
