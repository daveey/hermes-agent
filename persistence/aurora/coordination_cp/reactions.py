"""Pure original reaction/seen transitions over a joined owner source cut."""
from __future__ import annotations

import copy
import json
import time

from ...conversation.messages import Reaction, UnseenReaction
from ...core.errors import AuthorityRefusal, PermanentStoreError
from ...core.identity import MessageId

from .._runtime_physical import observation
from .._worker_graph_rows import bad, clocks
from .json_extract import extract
from .transaction import CoordinationClient, proven_conflict
from .transcript_edit import PATH, cell, prepare
from .transcript_reads import lineage
from .transcript_rows import increment, visible
from persistence.conversation.transcript import codec as row_codec, rows as row_rules

WRITE='runtime/transcript/reactions/replace'


def run(ctx,sid,reduce):
    ctx.require_writable()
    if ctx.coordination_owner is None:raise PermanentStoreError('Physical reactions require the existing owner')
    client=CoordinationClient(ctx.transport,ctx.coordination_owner)
    for attempt in range(4):
        epoch=observation(ctx)['epoch']
        if epoch is None:raise AuthorityRefusal('stale_epoch')
        reply=client.call(PATH+'read',session_id=sid,epoch=epoch)
        revisions,state=prepare(reply)
        touched=set()
        before=copy.deepcopy((state.sessions,state.messages))
        result=reduce(state,touched)
        ctx.require_writable()
        if before==(state.sessions,state.messages):return result
        body=dict(sessions=[{k:cell(v) for k,v in row.items()} for row in state.sessions.values()],
                  messages=[{k:cell(v) for k,v in row.items()} for row in state.messages],
                  touched=sorted(touched))
        try:
            ack=client.call(WRITE,session_id=sid,epoch=epoch,expected_revisions=revisions,expected_cut=reply['cut'],**body)
            if type(ack) is not dict or ack.keys()!={'revisions'} or clocks(ack['revisions'])!=revisions|dict(authority=revisions['authority']+1):
                raise bad()
        except AuthorityRefusal as exc:
            if attempt==3 or not proven_conflict(exc):raise
            continue
        return result
    raise AssertionError('unreachable bounded reaction conflict retry')


def write(state,row,meta,touched):
    touched.add(row['id'])
    row['display_metadata']=json.dumps(meta) if meta else None
    session=state.sessions[row['session_id']]
    session['transcript_revision']=increment(session['transcript_revision'],1)


def set_reaction(ctx,sid,mid,emoji,author):
    ctx.require_writable()
    if not sid or mid is None:return None
    now=time.time()
    def reduce(state,touched):
        ids=lineage(state.sessions,sid)
        row=next((r for r in state.messages if r['id']==mid and r['session_id'] in ids and visible(r)),None)
        if row is None:return None
        meta=row_rules._decode_display_metadata(row['display_metadata']) or {}
        items=meta.get('reactions')
        existing=[r for r in items if isinstance(r,dict)] if isinstance(items,list) else []
        reactions=[r for r in existing if r.get('author')!=author]
        previous=next((r for r in existing if r.get('author')==author),None)
        if emoji and (previous is None or previous.get('emoji')!=emoji):
            reactions.append(dict(emoji=row_codec._scrub_surrogates(emoji),author=author,at=now))
        if reactions:meta['reactions']=reactions
        else:meta.pop('reactions',None)
        write(state,row,meta,touched)
        return reactions
    raw=run(ctx,sid,reduce)
    if raw is None:return None
    return tuple(Reaction(emoji=r.get('emoji'),author=r.get('author'),at=float(r.get('at') or 0.),seen=bool(r.get('seen'))) for r in raw)


def take_unseen(ctx,sid,author):
    ctx.require_writable()
    if not sid:return ()
    def reduce(state,touched):
        ids=lineage(state.sessions,sid)
        pending=[]
        for row in state.messages:
            if row['session_id'] not in ids or not visible(row):continue
            raw=row['display_metadata']
            if isinstance(raw,bytes):raw=raw.decode('utf-8',errors='surrogateescape')
            try:value=extract(raw,'reactions',strict=True)
            except (ValueError,TypeError):value=None
            if value is None:continue
            meta=row_rules._decode_display_metadata(row['display_metadata'])
            items=meta.get('reactions') if meta else None
            if not isinstance(items,list):continue
            changed=False
            for reaction in items:
                if not isinstance(reaction,dict) or reaction.get('author')!=author or reaction.get('seen'):continue
                reaction['seen']=True;changed=True
                content=row_rules._decode_content(row['content'])
                pending.append(UnseenReaction(row_id=MessageId(row['id']),role=row['role'],emoji=reaction.get('emoji') or '',text=content if isinstance(content,str) else ''))
            if changed:write(state,row,meta,touched)
        return tuple(pending)
    return run(ctx,sid,reduce)
