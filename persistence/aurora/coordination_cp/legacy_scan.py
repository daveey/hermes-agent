"""Legacy candidate selection over an original physically scoped CP read cut.

The CP supplies original session predicate cells in started_at/id order and raw
state_meta keys in insertion order. This read does not authorize/adopt a row,
allocate an epoch, or use the profile label as an ownership boundary.
"""
from __future__ import annotations

from session_rules.legacy_local import not_client_labels

from ...authority.bindings import LegacyAdoptionScan
from ...authority.vocabulary import LEGACY_LOCAL_SOURCES, OwnerRule
from ...core.identity import SessionId
from ...sqlite.conversation._store.local import POLICY_PREFIX
from ...sqlite.conversation._store.local_migration import LEGACY_PREFIX
from .._worker_graph_rows import bad
from .transaction import CoordinationClient


def scan(client: CoordinationClient, rule: OwnerRule) -> LegacyAdoptionScan:
    out = client.call('runtime/sessions/legacy-adoption-scan')
    if out.keys() != {'sessions', 'keys'}:
        raise bad()
    rows, keys = out['sessions'], out['keys']
    if (not isinstance(rows, list) or not isinstance(keys, list) or max(len(rows), len(keys)) > 10000
            or any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys)):
        raise bad()
    ids, seen = [], set()
    refused = not_client_labels(rule)
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'id', 'source', 'session_key', 'chat_id', 'origin_json'}
                or not isinstance(row['id'], str) or not row['id'] or row['id'] in seen
                or any(not isinstance(row[name], (str, type(None)))
                       for name in ('source', 'session_key', 'chat_id', 'origin_json'))):
            raise bad()
        seen.add(row['id'])
        source = row['source']
        # SQL IN/NOT IN, not client_label's nonblank/strip predicate, and exact
        # IFNULL(TEXT,'')='', not Python truthiness or a NUL-terminated C string.
        if (source in LEGACY_LOCAL_SOURCES or (source is not None and source not in refused
                and all(row[name] in (None, '') for name in ('session_key', 'chat_id', 'origin_json')))):
            ids.append(SessionId(row['id']))
    marked = frozenset(key[len(prefix):] for key in keys for prefix in (POLICY_PREFIX, LEGACY_PREFIX)
                       if key.startswith(prefix))
    return LegacyAdoptionScan(session_ids=tuple(ids), marked=marked)
