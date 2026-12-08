"""One labelled graph/runtime observation; never exact hydration or a write grant.

No automatic constructor selects this reader. Retained policy/target custody and
later admission/claim/note fences remain separate obligations of the consumer.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime

from ...core.errors import AuthorityRefusal
from .._worker_graph_rows import bad, clocks
from .transaction import CoordinationClient, GraphSnapshot
from .typed_legacy_runtime import TypedLegacySession, decode as decode_runtime

KEYS = {'version', 'observed_at', 'runtime', 'graph', 'children', 'admissions',
        'conversation_id', 'native_turn_leases', 'imported_turn_leases'}


def _instant(value):
    try:
        if type(value) is not str:
            raise bad()
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise bad()
        return at
    except ValueError as exc:
        raise bad() from exc


def _rows(value):
    if type(value) is not list or len(value) > 10000:
        raise bad()
    return value


@dataclass(frozen=True)
class OriginObservation:
    runtime: TypedLegacySession
    graph: GraphSnapshot
    revisions: dict[str, int]
    facts: dict
    runtime_revisions: dict[str, int]


def read(ctx, session_id):
    if ctx.coordination_owner is None:
        raise AuthorityRefusal('storage_unavailable')
    value = CoordinationClient(ctx.transport, ctx.coordination_owner).call(
        'runtime/bindings/typed-legacy-origin/read', session_id=session_id)
    return decode(value, ctx.coordination_owner, session_id)


def decode(value, owner, session_id):
    if type(value) is not dict or value.keys() != KEYS or type(value['version']) is not int or value['version'] != 1:
        raise bad()
    _instant(value['observed_at'])
    if type(value['runtime']) is not dict:
        raise bad()
    runtime = decode_runtime(value['runtime'], owner, session_id)
    if runtime is None:
        raise bad()
    wire = value['graph']
    if type(wire) is not dict or wire.keys() != {'revisions', 'metadata', 'authority', 'ledger', 'workers'}:
        raise bad()
    revisions = clocks(wire['revisions'])
    graph = GraphSnapshot.decode({key: wire[key] for key in ('metadata', 'authority', 'ledger', 'workers')})
    if type(value['conversation_id']) is not str or not value['conversation_id']:
        raise bad()
    children = _rows(value['children'])
    if any(type(sid) is not str or not sid for sid in children) or len(set(children)) != len(children):
        raise bad()
    admissions = _rows(value['admissions'])
    seen = set()
    for row in admissions:
        if (type(row) is not dict or row.keys() != {'admission_id', 'status', 'generation'}
                or type(row['admission_id']) is not str or not row['admission_id']
                or row['admission_id'] in seen or row['status'] not in ('queued', 'started', 'unknown')
                or type(row['generation']) is not int or not 0 <= row['generation'] < 2**63):
            raise bad()
        seen.add(row['admission_id'])
    for row in _rows(value['native_turn_leases']):
        if type(row) is not dict or row.keys() != {'holder', 'expires_at'} or type(row['holder']) is not str or not row['holder']:
            raise bad()
        _instant(row['expires_at'])
    # These are redundant target-keyed facts, not independently trusted rows.
    imported = [dict(holder=row['holder'], expires_at=row['expires_at']) for row in graph.workers['turn_leases']
                if row['conversation_id'] == value['conversation_id']]
    if _rows(value['imported_turn_leases']) != imported:
        raise bad()
    guard = {key: value['runtime']['session'].get(key) for key in ('runtime_generation', 'runtime_revision')}
    if any(type(n) is not int or not 0 <= n < 2**63 for n in guard.values()):
        raise bad()
    return OriginObservation(runtime, graph, revisions, copy.deepcopy({key: value[key] for key in
        ('observed_at', 'conversation_id', 'children', 'admissions', 'native_turn_leases', 'imported_turn_leases')}), guard)
