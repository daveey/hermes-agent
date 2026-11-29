"""Pure row predicates shared by dispatch explanation and observation.

No configuration, subprocesses, caches, database writes or dispatch dry-runs.
"""
from __future__ import annotations


def unassigned(assignee: str | None, lane: str) -> dict | None:
    if assignee:
        return None
    return {'verdict': 'stop', 'detail': {
        'reason': 'no assignee' + ('' if lane == 'ready' else ' (review lane takes no default)')}}


def observe_rows(rows) -> dict:
    """Actually ask the row rule on eligible rows; all other rules stay unmeasured.

    An unassigned ready row requires config default resolution, which this
    canonical-row-only reader deliberately does not infer. Off-lane work is not
    a failed dispatch. Each entry names the exact tasks that were evaluated.
    """
    evaluated = {}
    for row in rows:
        status, assignee = row['status'], row['assignee']
        if status == 'review' or status == 'ready' and assignee:
            answer = unassigned(assignee, status)
            evaluated[row['id']] = answer or {'verdict': 'pass'}
    return {'unassigned': evaluated} if evaluated else {}
