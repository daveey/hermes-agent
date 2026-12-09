"""Physical addressed-row edits over the original joined transcript CAS."""
from __future__ import annotations

from ...core.errors import AuthorityRefusal

from persistence.conversation.transcript.ingress import sanitize_content_for_sql
from .._runtime_physical import observation
from .json_patch import merge
from .transaction import CoordinationClient
from .transcript_edit import PATH, prepare, run
from .transcript_rows import affinity, increment, remove, visible
from persistence.conversation.transcript import codec as row_codec, rows as row_rules


def valid_address(sid,rid):
    return bool(sid) and type(rid) is int and rid>0


def update(state,sid,row,**values):
    previous=dict(row)
    row.update(affinity(dict(values)))
    # UPDATE OF triggers fire even when the assigned values compare equal.
    model={'role','content','api_content','tool_calls','tool_call_id','tool_name',
           'reasoning','reasoning_content','reasoning_details'}
    display={'codex_reasoning_items','codex_message_items','display_kind','display_metadata'}
    bumps=int(bool(model.intersection(values)))+int(bool(display.intersection(values)))
    if bumps:state.sessions[sid]['transcript_revision']=increment(state.sessions[sid]['transcript_revision'],bumps)
    identity={'role','content','timestamp','tool_call_id','tool_calls','tool_name','display_kind'}
    if any(previous[k]!=row[k] for k in identity.intersection(values)):
        old=previous['display_identity']
        for peer in state.messages:
            if peer is row or (old is not None and peer['session_id']==sid and visible(peer) and peer['display_identity']==old):
                peer.update(display_identity=None,display_order=None)


def edit(ctx,sid,verb,*,rid=None,content=None,api=None,metadata=None,role=None,kind=None):
    ctx.require_writable()
    if verb in ('content','api','deactivate') and not valid_address(sid,rid):return False
    if verb=='kind' and (not sid or not content or not kind):return False
    if verb=='deactivate_kind' and (not sid or not kind):return 0
    encoded=affinity(dict(content=row_rules._encode_content(sanitize_content_for_sql(content) if verb=='content' else content)))['content']
    meta=None if metadata is None else row_rules._encode_display_metadata(dict(metadata))
    def reduce(state):
        target=[r for r in state.messages if r['session_id']==sid]
        if verb=='deactivate_kind':
            selected=[r for r in target if r['active']==1 and r['display_kind']==row_codec._scrub_surrogates(kind)]
        elif verb=='kind':
            selected=[r for r in target if r['active']==1 and r['role']==role and r['content']==encoded]
            selected=sorted(selected,key=lambda r:r['id'])[-1:]
        elif verb=='latest_api':
            selected=sorted([r for r in target if r['active']==1 and r['role']=='user'],key=lambda r:r['id'])[-1:]
            selected=[r for r in selected if r['content']==encoded]
        else:
            selected=[r for r in target if r['id']==rid and (verb=='deactivate' or r['active']==1 and r['role']=='user')]
            if verb=='api':selected=[r for r in selected if r['content']==encoded]
        for row in selected:
            if verb in ('deactivate','deactivate_kind'):remove(state,row,archive=True)
            elif verb in ('api','latest_api'):update(state,sid,row,api_content=row_codec._scrub_surrogates(api))
            elif verb=='kind':update(state,sid,row,display_kind=row_codec._scrub_surrogates(kind),display_metadata=meta)
            else:
                values=dict(content=encoded)
                if metadata is not None:
                    values.update(api_content=None,display_metadata=merge(row['display_metadata'],meta or '{}'))
                update(state,sid,row,**values)
        return len(selected) if verb=='deactivate_kind' else bool(selected)
    return run(ctx,sid,reduce,on_missing=lambda state:0 if verb=='deactivate_kind' else False)


def resolve(ctx,sid,rid):
    if not valid_address(sid,rid):return None
    client=CoordinationClient(ctx.transport,ctx.coordination_owner)
    epoch=observation(ctx)['epoch']
    if epoch is None:raise AuthorityRefusal('stale_epoch')
    _,state=prepare(client.call(PATH+'read',session_id=sid,epoch=epoch))
    target=[r for r in state.messages if r['session_id']==sid]
    row=next((r for r in target if r['id']==rid),None)
    if row is None:return None
    if row['active']:return rid
    clones=[r['id'] for r in target if r['active']==1 and r['id']>rid and r['role']==row['role']
            and r['content']==row['content'] and r['timestamp'] is not None and r['timestamp']==row['timestamp']]
    return clones[0] if len(clones)==1 else None
