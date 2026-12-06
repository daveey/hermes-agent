"""Original observation-only session transitions in the joined source CAS.

Host time is captured by callers, never replayed after unknown HTTP outcomes.
No session/projection/worker mutation is published outside the existing cut.
"""
from __future__ import annotations

import math

from ...conversation.sessions import bound_activity_description, normalize_activity_provenance
from .._worker_graph_rows import bad
from .original_compression import _order
from .transcript_edit import run
from .transcript_rows import increment


def edit(ctx, sid, reduce, *, missing=None):
    return run(ctx, sid, reduce, on_missing=lambda state:missing, operation='session_observation')


def touch(ctx, sid, when, description, provenance):
    if math.isnan(when):when=None
    def reduce(state):
        row=state.sessions[sid]
        prior=row['last_activity_at']
        if prior is None or when is not None and _order(prior) < _order(when):
            row.update(last_activity_at=when,last_activity_description=bound_activity_description(description),
                       last_activity_provenance=normalize_activity_provenance(provenance))
    return edit(ctx,sid,reduce)


def clear(ctx, sid):
    def reduce(state):
        row=state.sessions[sid]
        if not row['last_activity_description'] and (not row['last_activity_provenance'] or row['last_activity_provenance']=='unknown'):
            return
        row.update(last_activity_description='',last_activity_provenance='unknown')
    return edit(ctx,sid,reduce)


def cwd(ctx, sid, value, branch, root, replace):
    branch,root=(branch or '').strip(),(root or '').strip()
    def reduce(state):
        row=state.sessions[sid]
        generation=increment(row['git_metadata_generation'] if row['git_metadata_generation'] is not None else 0,1)
        # The original returns int(new generation) before commit. An
        # unrepresentable source result must refuse before publishing any row.
        try:result=int(generation)
        except (ValueError,TypeError,OverflowError) as exc:raise bad() from exc
        if row['cwd'] != value or replace:
            row.update(git_branch=branch or None,git_repo_root=root or None)
        else:
            if branch:row['git_branch']=branch
            if root:row['git_repo_root']=root
        row.update(cwd=value,git_metadata_generation=generation)
        return result
    return edit(ctx,sid,reduce)


def git(ctx, sid, value, generation, branch, root):
    branch,root=(branch or '').strip(),(root or '').strip()
    def reduce(state):
        row=state.sessions[sid]
        if row['cwd'] != value or row['git_metadata_generation'] != generation:return False
        if branch:row['git_branch']=branch
        if root:row['git_repo_root']=root
        return True
    return edit(ctx,sid,reduce,missing=False)
