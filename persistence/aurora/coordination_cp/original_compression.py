"""Original compression selection over exact, scoped original session cells.

This is NOT CP's projected lineage policy: that policy deliberately has different
semantics. The caller must supply one physically owned read cut with original
model_config TEXT and exact source epochs; JSONB/microsecond reconstruction is
not an acceptable input. No HTTP, clock, SQL callback or write occurs here.
"""
from __future__ import annotations

import itertools
import json
import math
from collections.abc import Mapping
from copy import deepcopy

from ...authority.bindings import local_session_id
from ...core.errors import AuthorityRefusal
from persistence.conversation.message_rules import EPOCH_MAX, EPOCH_MIN
from .json_extract import extract

_COLUMNS = frozenset({'id', 'parent_session_id', 'end_reason', 'model_config', 'source',
    'created_source', 'session_key', 'ended_at', 'started_at', 'last_activity_at'})
# Declared TEXT columns can still store BLOBs in the original SQLite table.
# Preserve actual storage classes; do not fabricate text before predicates.
# EPOCH_MIN/EPOCH_MAX retain the original inclusive query window.


def _bad():
    return AuthorityRefusal('storage_unavailable')


def _scalar(value):
    return value is None or type(value) in (str, int, float, bytes)


def _order(value):
    # SQLite's binary scalar ordering; bool is refused at the cut boundary.
    if value is None:
        return (0, 0)
    if type(value) in (int, float):
        return (1, value)
    return (2, value) if isinstance(value, str) else (3, value)


def _trusted(value):
    return type(value) in (int, float) and EPOCH_MIN <= value <= EPOCH_MAX


def _marker(row, key):
    try:
        raw = row['model_config']
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='surrogateescape')
        return extract(raw, key, strict=True)
    except (ValueError, TypeError, IndexError):
        return None


def _worker(row):
    delegated = _marker(row, '_delegate_from')
    return ((row['source'] == 'subagent' or row['created_source'] == 'subagent'
             or (delegated is not None and delegated != ''))
            and _marker(row, '_chat_adopted') is None)


class CompressionCut:
    """A detached original-cell cut. It grants no later write/adoption authority."""

    def __init__(self, sessions: list[dict], messages: list[dict]) -> None:
        if not isinstance(sessions, list) or not isinstance(messages, list):
            raise _bad()
        self._sessions = {}
        for row in sessions:
            if (not isinstance(row, Mapping) or row.keys() != _COLUMNS
                    or not isinstance(row['id'], str)
                    or any(not _scalar(row[key]) for key in _COLUMNS)
                    or any(type(row[key]) is float and math.isnan(row[key]) for key in _COLUMNS)
                    or row['id'] in self._sessions):
                raise _bad()
            self._sessions[row['id']] = deepcopy(dict(row))
        self._activity = {}
        for row in messages:
            if (not isinstance(row, Mapping) or row.keys() != {'session_id', 'timestamp'}
                    or not isinstance(row['session_id'], str) or not _scalar(row['timestamp'])
                    or type(row['timestamp']) is float and math.isnan(row['timestamp'])):
                raise _bad()
            value = row['timestamp']
            if _trusted(value):
                sid = row['session_id']
                self._activity[sid] = max(value, self._activity.get(sid, value))

    def validate(self, receipt: Mapping, receipts: Mapping[str, str | None]) -> str:
        """Validate a raw original receipt against this same detached session cut.

        `receipts` must belong to the same physical read cut, not a follow-up
        graph read. No successful result grants a later write transaction.
        """
        try:
            sid = receipt['session_id']
            if ('legacy_session_id' not in receipt and sid != local_session_id(
                    receipt['profile_id'], receipt['principal_id'], receipt['request_id'])):
                raise _bad()
            root = receipt.get('legacy_session_id', sid)
            if 'legacy_session_id' in receipt:
                expected = {key: receipt[key] for key in
                            ('session_id', 'profile_id', 'principal_id', 'legacy_session_id')}
                if root != sid or json.loads(receipts.get('gateway.local_legacy.v1:'+root)) != expected:
                    raise _bad()
            lineage = receipt.get('lineage', [root])
            if (not isinstance(lineage, list) or not lineage or len(set(lineage)) != len(lineage)
                    or lineage[0] != root or lineage[-1] != receipt['entry']['session_id']):
                raise _bad()
            for parent_id, child_id in itertools.pairwise(lineage):
                parent, child = self._sessions.get(parent_id), self._sessions.get(child_id)
                if parent is None or child is None or child['parent_session_id'] != parent_id:
                    raise _bad()
                if parent['end_reason'] == 'session_reset':
                    valid = json.loads(child['model_config'] or '{}').get('_reset_from') == parent_id
                else:
                    valid = parent['end_reason'] == 'compression' and self.step(parent_id) == child_id
                if not valid:
                    raise _bad()
            if self.step(lineage[-1]) is not None:
                raise _bad()
            return lineage[-1]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            if isinstance(exc, AuthorityRefusal):
                raise
            raise _bad() from exc

    def _last_active(self, child):
        values = [child['last_activity_at'], self._activity.get(child['id'])]
        trusted = [value for value in values if _trusted(value)]
        if trusted:
            return max(trusted)
        return child['started_at'] if _trusted(child['started_at']) else None

    def step(self, parent_id: str) -> str | None:
        parent = self._sessions.get(parent_id)
        if parent is None or parent['end_reason'] != 'compression':
            return None
        candidates = []
        for child in self._sessions.values():
            if (child['parent_session_id'] != parent_id or child['source'] == 'tool'
                    or any(_marker(child, key) is not None for key in
                           ('_branched_from', '_delegate_from', '_reset_from'))):
                continue
            # Parent is necessarily compression-ended, so the original legacy
            # same-peer reset heuristic cannot match this particular query.
            delegated = ((child['created_source'] == 'subagent'
                          or _marker(child, '_delegate_from') not in (None, ''))
                         and _marker(child, '_reset_from') is None
                         and _marker(child, '_chat_adopted') is None)
            if not _worker(parent) and delegated:
                continue
            priority = 2 if child['end_reason'] == 'compression' else 1 if child['ended_at'] is None else 0
            candidates.append((priority, _order(self._last_active(child)),
                               _order(child['started_at']), child['id']))
        return max(candidates)[-1] if candidates else None