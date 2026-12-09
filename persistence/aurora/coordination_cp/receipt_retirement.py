"""Conservative retirement from permanent deletion evidence in one owner CAS.

Absence, age, ended_at and archive hooks are not deletion evidence. A permanent
own-profile deletion fence is required for EVERY receipt lineage member. Keep
replay fences/results and an immutable audit copy; never delete session history.
"""
from __future__ import annotations

import json
import math

from ...sqlite.conversation._store.local import POLICY_PREFIX
from ...sqlite.conversation._store.retirement import RETIRED_PREFIX
from ...core.canonical import canonical_json
from .binding_rows import raw_delete, raw_get, raw_has, raw_put, raw_rows

AUDIT_PREFIX = 'gateway.local_policy.retired.v1:'


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate deletion evidence')
        result[key] = value
    return result


def _deleted(state, sid):
    try:
        evidence = json.loads(raw_get(state, RETIRED_PREFIX + sid), object_pairs_hook=_unique)
        return (isinstance(evidence, dict) and evidence.keys() == {'own', 'retired_at'} and evidence['own'] is True
                and type(evidence['retired_at']) in (float, int)
                and math.isfinite(evidence['retired_at']) and evidence['retired_at'] > 0)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False


def _members(key, text):
    try:
        receipt = json.loads(text, object_pairs_hook=_unique)
        if canonical_json(receipt) != text:
            return None
        sid = key[len(POLICY_PREFIX):]
        lineage = receipt.get('lineage', [sid])
        current = receipt['entry']['session_id']
        if (receipt['session_id'] != sid or not isinstance(lineage, list) or not lineage
                or any(not isinstance(item, str) or not item for item in lineage)
                or len(set(lineage)) != len(lineage) or lineage[0] != sid or lineage[-1] != current):
            return None
        return set(lineage)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None


def _routed(state, members):
    for row in state.authority['routing']:
        try:
            entry = json.loads(row['entry_json'])
        except (TypeError, ValueError):
            return True
        if not isinstance(entry, dict) or entry.get('session_id') in members:
            return True
    return False


def retire_deleted(state):
    """Called only inside an epoch-fenced graph write; CAS revalidates evidence.

    Existing targets/peers, routes, lease rows or execution/delegation custody
    veto retirement even alongside a fence. Unknown/malformed evidence is kept.
    No TTL, independent physical-session absence read or post-delete callback.
    """
    retired = []
    for row in list(raw_rows(state)):
        key, text = row['key'], row['value']
        if not key.startswith(POLICY_PREFIX):
            continue
        members = _members(key, text)
        if not members or not all(_deleted(state, sid) for sid in members):
            continue
        if any(r['session_id'] in members for table in ('targets', 'peers') for r in state.authority[table]):
            continue
        if any(r['session_id'] in members and r['status'] != 'terminal' for r in state.workers['executions']):
            continue
        if any(r[column] in members for table, column in (
                ('turn_leases', 'conversation_id'), ('compression_locks', 'session_id'), ('handoffs', 'session_id'))
                for r in state.workers[table]):
            continue
        # These ledgers can retain opaque successor/checkpoint custody. Do not
        # infer terminality by parsing a partial record or dropping its payload.
        if state.ledger['delegations'] or state.ledger['subagents']:
            continue
        if _routed(state, members):
            continue
        audit = AUDIT_PREFIX + key[len(POLICY_PREFIX):]
        if raw_has(state, audit) and raw_get(state, audit) != text:
            continue
        raw_put(state, audit, text)
        raw_delete(state, {key})
        retired.append(key[len(POLICY_PREFIX):])
    return tuple(retired)
