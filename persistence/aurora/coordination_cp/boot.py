"""Original boot predicate over one physical CP statement snapshot.

Only reads: choosing a boot candidate neither adopts history nor authorizes a
later write. Restore must still recheck the owner, lineage and runtime epoch.
"""
from __future__ import annotations

from ...core.errors import AuthorityRefusal, StoreUnavailable, TransientStoreError
from ...core.identity import SessionId
from ...sqlite.conversation._store.local import POLICY_PREFIX
from ...sqlite.conversation._store.retirement import VIEWER_CLOSE_PREFIX
from .._worker_graph_rows import bad
from .json_extract import extract
from .subagent_rows import text_affinity
from .transaction import CoordinationClient


def select(value) -> list[SessionId]:
    if not isinstance(value, dict) or value.keys() != {'receipts', 'sessions', 'pending_admissions'}:
        raise bad()
    receipts, sessions, pending = value['receipts'], value['sessions'], value['pending_admissions']
    if not all(isinstance(rows, list) and len(rows) <= 10000 for rows in (receipts, sessions, pending)):
        raise bad()
    for row in receipts:
        if (not isinstance(row, dict) or row.keys() != {'key', 'value'} or not isinstance(row['key'], str)
                or not isinstance(row['value'], (str, type(None)))):
            raise bad()
    for row in sessions:
        if (not isinstance(row, dict) or row.keys() != {'session_id', 'ended', 'end_reason'}
                or not isinstance(row['session_id'], str) or type(row['ended']) is not bool
                or not isinstance(row['end_reason'], (str, type(None)))):
            raise bad()
    if any(not isinstance(sid, str) for sid in pending):
        raise bad()
    if len({r['key'] for r in receipts}) != len(receipts) or len({r['session_id'] for r in sessions}) != len(sessions):
        raise bad()
    saved = {row['key']: row['value'] for row in receipts}
    targets = {row['session_id']: row for row in sessions}
    result = []
    # The original covering partial index scans policy keys in binary order.
    for key in sorted(saved):
        if not key.startswith(POLICY_PREFIX):
            continue
        try:
            entry = extract(saved[key], 'entry', strict=True, object_only=True)
            target = text_affinity(extract(entry, 'session_id', strict=True))
        except (TypeError, ValueError, IndexError):
            target = None
        session = targets.get(target)
        # SQL substr stops at NUL for the predicates; the public returned key
        # suffix still retains the complete original TEXT, including that NUL.
        owner = key.split('\x00', 1)[0][len(POLICY_PREFIX):]
        if (session is None or not session['ended'] or session['end_reason'] == 'compression'
                or owner in pending or VIEWER_CLOSE_PREFIX+owner in saved):
            result.append(SessionId(key[len(POLICY_PREFIX):]))
    return result


def read(client: CoordinationClient) -> list[SessionId]:
    try:
        reply = client.call('runtime/boot/read')
    except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
        exc.coordination_retry_safe = True
        raise
    except AuthorityRefusal as exc:
        if exc.reason in {'storage_unavailable', 'revision_conflict'}:
            exc.coordination_retry_safe = True
        raise
    return select(reply)
