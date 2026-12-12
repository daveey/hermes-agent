"""Pure finished-close reduction over original graph plus remote session facts.

The CP re-observes predicate facts under the same four locks as the graph CAS;
there is no pretend transaction across independent session and metadata calls.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import VIEWER_CLOSE_PREFIX
from persistence.aurora._worker_graph_rows import DOMAINS, bad
from persistence.aurora.coordination_cp.binding_rows import raw_delete, raw_get, raw_rows
from persistence.aurora.coordination_cp.json_extract import extract
from persistence.aurora.coordination_cp.runtime_state import _CLOSE_PATTERN, _epoch
from persistence.aurora.coordination_cp.subagent_rows import text_affinity
from persistence.aurora.coordination_cp.transaction import GraphSnapshot, GraphTransaction


def _observation(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != {'sessions', 'pending_admissions', 'pending_workers'}:
        raise bad()
    rows = value['sessions']
    if not isinstance(rows, list):
        raise bad()
    ids = []
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'session_id', 'ended', 'end_reason'}
                or not isinstance(row['session_id'], str) or type(row['ended']) is not bool
                or not isinstance(row['end_reason'], (str, type(None)))):
            raise bad()
        ids.append(row['session_id'])
    if ids != sorted(set(ids)):
        raise bad()
    for name in ('pending_admissions', 'pending_workers'):
        items = value[name]
        if not isinstance(items, list) or any(not isinstance(item, str) for item in items) or items != sorted(set(items)):
            raise bad()
    return copy.deepcopy(value)


@dataclass
class ObservedGraph(GraphSnapshot):
    observation: dict[str, Any]

    @classmethod
    def decode(cls, value: Any) -> ObservedGraph:
        graph = GraphSnapshot.decode({name: value[name] for name in DOMAINS})
        return cls(**{name: getattr(graph, name) for name in DOMAINS}, observation=_observation(value['observation']))

    def wire(self) -> dict[str, Any]:
        return {**super().wire(), 'observation': _observation(self.observation)}


class SessionObservationTransaction(GraphTransaction[ObservedGraph]):
    path = 'worker-graph/session-observation'
    domains = (*DOMAINS, 'observation')
    snapshot_type = ObservedGraph


def forget_finished(state: ObservedGraph, epoch: int) -> int:
    _epoch(state, epoch)
    sessions = {row['session_id']: row for row in state.observation['sessions']}
    admissions = set(state.observation['pending_admissions'])
    workers = set(state.observation['pending_workers'])
    workers.update(row['session_id'] for row in state.workers['executions']
                   if row['status'] in ('registered', 'running', 'unknown'))
    gone = set()
    for row in raw_rows(state):
        key = row['key']
        text_key = key.split('\x00', 1)[0]
        if not _CLOSE_PATTERN.match(text_key):
            continue
        owner = text_key[len(VIEWER_CLOSE_PREFIX):]
        try:
            entry = extract(raw_get(state, POLICY_PREFIX+owner), 'entry', strict=True)
            target = text_affinity(extract(entry, 'session_id', strict=True))
        except (TypeError, ValueError, IndexError):
            continue
        session = sessions.get(target)
        if session is None or not session['ended'] or session['end_reason'] == 'compression':
            continue
        if owner in admissions or owner in workers or target in workers:
            continue
        gone.add(key)
    raw_delete(state, gone)
    return len(gone)