"""Detached results: lineage deduplication and append share the physical CAS."""
from __future__ import annotations

import copy
import time

from ...core.identity import MessageId
from ...core.errors import PermanentStoreError
from .json_extract import extract
from .transcript_edit import run
from .transcript_rows import guards, increment, insert, staged_identity


def field(raw,key):
    if raw is None:return None
    try:
        if isinstance(raw,bytes):raw=raw.decode('utf-8')
        return extract(raw,key)
    except (ValueError,TypeError,UnicodeError) as exc:
        raise PermanentStoreError('Malformed original detached-result metadata') from exc


def append(ctx,sid,content,kind,metadata,*,delegation=False):
    ctx.require_writable()
    metadata=copy.deepcopy(dict(metadata))
    if delegation and not metadata.get('delegation_id'):
        raise ValueError('Delegation delivery requires a stable delegation_id')
    message=dict(role='user',content=content,display_kind=kind,display_metadata=metadata,timestamp=time.time())
    message['_prepared_identity']=staged_identity(message)
    def reduce(state):
        lineage=[];current=sid
        while current and current not in lineage:
            lineage.append(current)
            parent=state.sessions.get(state.sessions[current]['parent_session_id'])
            current=parent['id'] if parent is not None and parent['end_reason']=='compression' else None
        for source in lineage:
            for row in state.messages:
                if row['session_id']!=source:continue
                if delegation:
                    if row['display_kind'] not in ('async_delegation_complete','hidden'):continue
                    unit=field(row['display_metadata'],'delegation_id')
                    notice=field(row['display_metadata'],'delivery_notice')
                    matched=unit==metadata['delegation_id'] and ('' if notice is None else notice)==metadata.get('delivery_notice','')
                else:
                    unit=field(row['display_metadata'],'completion_admission')
                    matched=unit is not None and unit==metadata['completion_admission']
                if matched:return MessageId(row['id'])
        guards(state,sid,reject=True,reject_compression=False)
        items=[copy.deepcopy(message)]
        count,_=insert(state,sid,items,keep_reasoning=True,prune_checkpoints=False)
        state.sessions[sid]['message_count']=increment(state.sessions[sid]['message_count'],count)
        return MessageId(items[0]['_row_id'])
    return run(ctx,sid,reduce)


def ensure_display(ctx,sid):
    from .transcript_compact import _reconcile
    def reduce(state):
        if any(r['session_id']==sid and (r['active']==1 or r['compacted']==1)
               and (r['display_identity'] is None or r['display_order'] is None) for r in state.messages):
            _reconcile(state,sid)
    return run(ctx,sid,reduce,on_missing=lambda state:None)
