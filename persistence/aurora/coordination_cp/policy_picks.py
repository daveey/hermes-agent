"""Policy-pick history over original raw receipts, including pre-picks branches.

No session metadata projection, session-row existence predicate, SQL evaluator or
new clock: this read consumes exactly one owner-scoped worker-graph snapshot.
"""
from __future__ import annotations

import json

from persistence.authority.metadata_keys import POLICY_PREFIX
from .binding_rows import raw_get, raw_rows
from .json_extract import extract

_PREFIX = 'gateway.mutation.v1.'
_OPERATIONS = ('model', 'reasoning', 'workspace')


def _less(value, bound):
    # json_extract has no column affinity. SQLite compares storage classes:
    # numbers before TEXT, then bytewise TEXT. NULL never satisfies '<'.
    if value is None or bound is None:
        return False
    if isinstance(value, (int, float)):
        return isinstance(bound, str) or value < bound
    if isinstance(bound, (int, float)):
        return False
    return value < bound


def _results(state):
    results = []
    # Original GLOB uses the binary state_meta key index, including fetchone's
    # legacy branch selection. GLOB sees NUL-terminated keys, not LIKE folding.
    for row in sorted(raw_rows(state), key=lambda row: row['key']):
        if not row['key'].split('\x00', 1)[0].startswith(_PREFIX):
            continue
        try:
            result = extract(row['value'], 'result', strict=True, object_only=True)
        except (TypeError, ValueError, IndexError):
            continue
        if result is not None:
            results.append(result)
    return results


def picks_on(state, session_id: str) -> set[str]:
    results = _results(state)

    def inherited(sid, before=None):
        picked = set()
        branch = None
        for result in results:
            operation = extract(result, 'operation', strict=True)
            if (operation in _OPERATIONS and extract(result, 'status', strict=True) != 'deferred'
                    and extract(result, 'session_id', strict=True) == sid
                    and (before is None or _less(extract(result, 'revision', strict=True), before))):
                picked.add(operation)
            if (branch is None and operation == 'branch'
                    and extract(result, 'branched_session_id', strict=True) == sid):
                branch = (extract(result, 'session_id', strict=True), extract(result, 'revision', strict=True))
        saved = raw_get(state, POLICY_PREFIX+sid)
        if saved is None:
            return picked
        receipt = json.loads(saved)
        if 'picks' in receipt:
            return picked | set(receipt['picks'])
        return picked | inherited(*branch) if branch is not None else picked

    return inherited(session_id)
