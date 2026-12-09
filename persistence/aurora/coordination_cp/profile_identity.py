"""Public profile identity operations over one seven-domain CP transaction.

No session HTTP calls occur inside the reducer. Renaming the logical profile
never rewrites the physical install/profile_home owner or receipt profile_id.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ...housekeeping.profile_identity import ProfileIdentityCollision, ProfilePurgeCounts, ProfileRekeyCounts
from persistence.authority.metadata_keys import API_BINDING_PREFIX, POLICY_PREFIX
from .profile_graph import ProfileSnapshot, ProfileTransaction


def _object(raw: Any) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _moved(key: Any, old: str, new: str) -> str | None:
    prefix = f'agent:{old}:'
    return f'agent:{new}:' + key[len(prefix):] if isinstance(key, str) and key.startswith(prefix) else None


def _entry(entry: dict, old: str, new: str) -> bool:
    changed = False
    moved = _moved(entry.get('session_key'), old, new)
    if moved is not None:
        entry['session_key'] = moved
        changed = True
    origin = entry.get('origin')
    if isinstance(origin, dict) and origin.get('profile') == old:
        origin['profile'] = new
        changed = True
    return changed


def _scalar(rows: list[dict], column: str, old: str, new: str, *, namespace: bool = False) -> int:
    count = 0
    for row in rows:
        value = _moved(row[column], old, new) if namespace else new if row[column] == old else None
        if value is not None:
            row[column] = value
            count += 1
    return count


def _receipts(rows: list[dict], prefix: str, old: str, new: str) -> int:
    count = 0
    for row in rows:
        if not row['key'].startswith(prefix):
            continue
        payload = _object(row['value'])
        if payload is None:
            continue
        changed = False
        moved = _moved(payload.get('route'), old, new)
        if moved is not None:
            payload['route'] = moved
            changed = True
        entry = payload.get('entry')
        if isinstance(entry, dict) and _entry(entry, old, new):
            changed = True
        if changed:
            row['value'] = json.dumps(payload, ensure_ascii=False)
            count += 1
    return count


def rekey(state: ProfileSnapshot, old: str, new: str) -> ProfileRekeyCounts:
    routing = state.authority['routing']
    destinations = {(row['scope'], row['session_key']) for row in routing}
    for row in routing:
        moved = _moved(row['session_key'], old, new)
        if moved is not None and (row['scope'], moved) in destinations:
            raise ProfileIdentityCollision(new, f"profile routing collision in scope {row['scope']!r}: {moved!r}")
    for label, table, keys in (('modes', 'telegram_dm_topic_mode', ('chat_id',)),
                                ('bindings', 'telegram_dm_topic_bindings', ('chat_id', 'thread_id'))):
        existing = {tuple(row[key] for key in keys) for row in state.topics[label] if row['profile_name'] == new}
        if any(tuple(row[key] for key in keys) in existing for row in state.topics[label] if row['profile_name'] == old):
            raise ProfileIdentityCollision(new, f'profile identity collision in {table}')
    # All collision checks precede mutations, including the raw receipt edits.
    obligations = state.gateway['obligations']
    bindings = state.topics['bindings']
    counts = dict(
        gateway_heartbeats_profile=_scalar(state.gateway['heartbeats'], 'profile', old, new),
        delivery_obligations_adapter_profile=_scalar(obligations, 'adapter_profile', old, new),
        delivery_obligations_session_key=_scalar(obligations, 'session_key', old, new, namespace=True),
        telegram_dm_topic_mode_profile_name=_scalar(state.topics['modes'], 'profile_name', old, new),
        telegram_dm_topic_bindings_profile_name=_scalar(bindings, 'profile_name', old, new),
        telegram_dm_topic_bindings_session_key=_scalar(bindings, 'session_key', old, new, namespace=True),
    )
    routing_count = 0
    for row in routing:
        moved = _moved(row['session_key'], old, new)
        if moved is None:
            continue
        row['session_key'] = moved
        payload = _object(row['entry_json'])
        if payload is not None:
            _entry(payload, old, new)
            row['entry_json'] = json.dumps(payload, ensure_ascii=False)
        routing_count += 1
    counts['gateway_routing'] = routing_count
    peers = state.authority['peers']
    _scalar(peers, 'profile_name', old, new)
    _scalar(peers, 'session_key', old, new, namespace=True)
    for row in peers:
        payload = _object(row['origin_json'])
        if payload is not None and payload.get('profile') == old:
            payload['profile'] = new
            row['origin_json'] = json.dumps(payload, ensure_ascii=False)
    _scalar(state.authority['targets'], 'route', old, new, namespace=True)
    counts['api_binding_receipts'] = _receipts(state.authority['receipts'], API_BINDING_PREFIX, old, new)
    counts['local_policy_receipts'] = _receipts(state.authority['receipts'], POLICY_PREFIX, old, new)
    return ProfileRekeyCounts(**counts)


def _delete(rows: list[dict], predicate) -> int:
    kept = [row for row in rows if not predicate(row)]
    count = len(rows) - len(kept)
    rows[:] = kept
    return count


def purge(state: ProfileSnapshot, name: str, now: float) -> ProfilePurgeCounts:
    def owned(row):
        value = row['session_key']
        return isinstance(value, str) and value.startswith(f'agent:{name}:')

    routing = _delete(state.authority['routing'], owned)
    heartbeats = _delete(state.gateway['heartbeats'], lambda row: row['profile'] == name)
    obligations = 0
    for row in state.gateway['obligations']:
        if (row['adapter_profile'] == name or owned(row)) and row['state'] not in ('delivered', 'abandoned'):
            row.update(state='abandoned', updated_at=now)
            obligations += 1
    modes = _delete(state.topics['modes'], lambda row: row['profile_name'] == name)
    bindings = _delete(state.topics['bindings'], lambda row: row['profile_name'] == name or owned(row))
    _delete(state.authority['peers'], lambda row: row['profile_name'] == name or owned(row))
    return ProfilePurgeCounts(gateway_routing=routing, gateway_heartbeats=heartbeats, delivery_obligations=obligations,
                              telegram_dm_topic_mode=modes, telegram_dm_topic_bindings=bindings)


class CPProfileIdentity:
    def __init__(self, transaction: ProfileTransaction) -> None:
        self._transaction = transaction

    def rekey_profile(self, old_name: str, new_name: str) -> ProfileRekeyCounts:
        old, new = (old_name or '').strip(), (new_name or '').strip()
        if not old or not new or old == new:
            return ProfileRekeyCounts()
        return self._transaction.run(lambda state: rekey(state, old, new), write=True)

    def purge_profile(self, profile: str) -> ProfilePurgeCounts:
        name = (profile or '').strip()
        if not name:
            return ProfilePurgeCounts()
        now = time.time()  # Captured once, not rerun by a CAS-conflict reducer.
        return self._transaction.run(lambda state: purge(state, name, now), write=True)
