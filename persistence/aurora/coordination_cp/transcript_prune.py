"""Original in-place prune boundary over a detached CP transcript cut.

The archived twin, in-place version, source sequence, display slots, config and
optional lease renewal publish together. No SQL evaluator or connection facade.
"""
from __future__ import annotations

import copy
import json

from ...conversation.messages import PruneRewriteResult
from ...core.errors import AuthorityRefusal, PruneRowStale, PruneRowUnresolved
from ...core.identity import MessageId
from persistence.conversation.transcript.records import _held_dict, _message_dict, _pruned_original

from persistence.conversation.transcript.codec import _MESSAGE_WRITE_COLUMNS, _parse_tool_calls
from persistence.conversation.transcript.repair import _PRUNE_FIXED_COLUMNS
from persistence.conversation.model_config import _parse_model_config
from persistence.conversation.transcript.repair import transcript_row_snapshot
from .._runtime_physical import observation
from .transaction import CoordinationClient
from .transcript_compact import _identity, _reconcile
from .transcript_edit import PATH, prepare, run
from .transcript_rows import affinity, guards, increment, visible
from persistence.conversation.transcript import rows as row_rules
from persistence.conversation import message_rules
from persistence.conversation.transcript import codec as row_rules_neutral_codec


def _call_ids(calls):
    return [call.get('id') if isinstance(call,dict) else None for call in (_parse_tool_calls(calls) or [])]


def _resolve(target,sid,message):
    role=message.get('role')
    if role not in ('assistant','tool') or message.get('_absorbed_row_ids'):
        raise PruneRowUnresolved(sid)
    live=[row for row in target if row['active']==1]
    rid=message.get('_row_id')
    if type(rid) is int and rid>0:ids=[rid]
    elif role=='tool' and message.get('tool_call_id'):
        ids=[r['id'] for r in live if r['role']=='tool' and r['tool_call_id']==message['tool_call_id']]
    elif role=='assistant' and _call_ids(message.get('tool_calls')):
        ids=[r['id'] for r in live if r['role']=='assistant' and r['tool_calls'] is not None
             and _call_ids(r['tool_calls'])==_call_ids(message.get('tool_calls'))]
    else:
        content=message.get('content')
        stored=row_rules._encode_content(row_rules_neutral_codec._loaded_view_content(role,content)) if isinstance(content,str) else None
        ids=[r['id'] for r in live if r['role']==role and r['content']==stored] if stored is not None else []
    if len(ids)!=1:raise PruneRowUnresolved(sid,f'{len(ids)} live rows match a pruned {role} message')
    row=next((r for r in live if r['id']==ids[0]),None)
    if row is None or row['role']!=role:raise PruneRowStale(sid)
    snapshot=message.get(message_rules.DB_ROW_SNAPSHOT)
    if isinstance(snapshot,str):
        stale=transcript_row_snapshot(row)!=snapshot
    else:stale=_identity(message)!=_identity(row,stored=True)
    if stale:raise PruneRowStale(sid)
    return row


def _apply(state,sid,row,columns,values,order,identity):
    twin=copy.deepcopy(row);state.sequence+=1
    twin.update(id=state.sequence,active=0,compacted=1,display_order=None)
    peers=[r['display_order'] for r in state.messages if r['session_id']==sid and visible(r)
           and identity is not None and r['display_identity']==identity and r['display_order'] is not None]
    twin['display_order']=min(peers) if peers else twin['id']
    state.messages.append(twin)
    peers=[r for r in state.messages if r is not row and r['session_id']==sid and visible(r)
           and identity is not None and r['display_identity']==identity] if identity is not None else [twin]
    slots={r['id']:r['display_order'] for r in peers}
    previous=dict(row)
    row.update(zip(columns,values,strict=True));affinity(row)
    identity_fields=('role','content','timestamp','tool_call_id','tool_calls','tool_name','display_kind')
    if any(previous[k]!=row[k] for k in identity_fields):
        current_identity=previous['display_identity']
        for peer in state.messages:
            if peer is row or (current_identity is not None and peer['session_id']==sid
                               and visible(peer) and peer['display_identity']==current_identity):
                peer.update(display_identity=None,display_order=None)
    transcript={'role','content','api_content','tool_calls','tool_call_id','tool_name','reasoning','reasoning_content','reasoning_details'}
    display={'codex_reasoning_items','codex_message_items','display_kind','display_metadata'}
    bumps=int(bool(transcript.intersection(columns)))+int(bool(display.intersection(columns)))
    if bumps:state.sessions[sid]['transcript_revision']=increment(state.sessions[sid]['transcript_revision'],bumps)
    # Identity UPDATE trigger may clear peers, but the original boundary restores
    # their exact pre-update identity/slot before assigning the new live identity.
    for peer in peers:peer.update(display_identity=identity,display_order=order if slots[peer['id']] is None else slots[peer['id']])
    row.update(display_identity=row_rules._display_identity(row_rules._display_dedupe_key(None,row)),display_order=order)


def rewrite(ctx,sid,changes,*,model_config_patch=None,turn_lease_holder=None,turn_lease_ttl_seconds=300.):
    pairs=[(_pruned_original(change),_message_dict(change.replacement)) for change in changes]
    for _,replacement in pairs:replacement.pop(message_rules.DB_ROW_SNAPSHOT,None)
    patch=None if model_config_patch is None else copy.deepcopy(dict(model_config_patch))
    def reduce(state):
        if turn_lease_holder:guards(state,sid,holder=turn_lease_holder,ttl=turn_lease_ttl_seconds)
        target=sorted((r for r in state.messages if r['session_id']==sid),key=lambda r:r['id'])
        if any(visible(r) and (r['display_order'] is None or r['display_identity'] is None) for r in target):
            _reconcile(state,sid)
        updates=[];snapshots=[None]*len(pairs)
        # Resolve and compare the entire input against the same pre-edit cut.
        # Repeated addresses retain the source transaction's ordered updates.
        for index,(before,after) in enumerate(pairs):
            row=_resolve(target,sid,before)
            if after.get('role')!=row['role']:raise PruneRowUnresolved(sid)
            def serialize(message):
                return row_rules._message_row_params(None,sid,row['role'],message,
                    _parse_tool_calls(message.get('tool_calls')),row['timestamp'],keep_reasoning=row['role']=='assistant')
            prior,proposed=serialize(before),serialize(after)
            changed=[c for c,a,b in zip(_MESSAGE_WRITE_COLUMNS,prior,proposed,strict=True) if a!=b and c not in _PRUNE_FIXED_COLUMNS]
            if changed:
                values=[v for c,v in zip(_MESSAGE_WRITE_COLUMNS,proposed,strict=True) if c in changed]
                updates.append((index,row,changed,values,row['display_order'] if row['display_order'] is not None else row['id'],row['display_identity']))
        for index,row,columns,values,order,identity in updates:
            _apply(state,sid,row,columns,values,order,identity)
            snapshots[index]=transcript_row_snapshot(row)
        if patch is not None:
            config=_parse_model_config(state.sessions[sid]['model_config'])
            for key,value in patch.items():
                if value is None:config.pop(key,None)
                else:config[key]=value
            state.sessions[sid]['model_config']=json.dumps(config) if config else None
        return PruneRewriteResult(rewritten=len(updates),snapshots=tuple(snapshots))
    def missing(state):
        if patch is not None:raise ValueError(f'Session not found: {sid}')
        for before,after in pairs:_resolve([],sid,before)
        return PruneRewriteResult(rewritten=0,snapshots=())
    return run(ctx,sid,reduce,on_missing=missing)


def held_ids(target,held):
    from session_rules.turns import message_uid_or_none
    exact=[m for m in held if m.get('_db_persisted') and m.get('role') in ('user','assistant','tool')]
    by_id={m['_row_id']:m for m in exact if type(m.get('_row_id')) is int and m['_row_id']>0}
    by_uid={m['message_uid']:m for m in exact if not (type(m.get('_row_id')) is int and m['_row_id']>0)
            and isinstance(m.get(message_rules.DB_ROW_SNAPSHOT),str) and message_uid_or_none(m) is not None}
    stored={r['id']:r for r in target if r['id'] in by_id};logical={}
    for uid,message in by_uid.items():
        candidates=[r for r in target if r['active']==1 and r['role']==message['role'] and r['message_uid']==uid]
        if candidates:logical[uid]=max(candidates,key=lambda r:r['id'])
    mismatches=[]
    for message in exact:
        rid=message.get('_row_id')
        row=stored.get(rid) if type(rid) is int and rid>0 else logical.get(message_uid_or_none(message) or '')
        if row is None or not int(row['active'] or 0):continue
        snapshot=message.get(message_rules.DB_ROW_SNAPSHOT)
        stale=transcript_row_snapshot(row)!=snapshot if isinstance(snapshot,str) else _identity(message)!=_identity(row,stored=True)
        if stale:mismatches.append(MessageId(row['id']))
    return tuple(mismatches)


def rewritten(ctx,sid,held):
    client=CoordinationClient(ctx.transport,ctx.coordination_owner)
    epoch=observation(ctx)['epoch']
    if epoch is None:raise AuthorityRefusal('stale_epoch')
    _,state=prepare(client.call(PATH+'read',session_id=sid,epoch=epoch))
    return held_ids([r for r in state.messages if r['session_id']==sid],[_held_dict(m) for m in held])
