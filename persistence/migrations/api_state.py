"""Explicit offline import of a sealed API auxiliary-store snapshot.

This is never called by gateway startup. Install the Aurora-only runtime first,
retain the original DB/WAL/journal generation, and use a checkpointed standalone
snapshot made after old writers have relinquished it. This imports operational
API identities/cached envelopes, not historical session backfill. No source is
removed and no existing Aurora document is overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from persistence.aurora.coordination_cp.document import CPDocument
from persistence.core.errors import PermanentStoreError

MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_ROWS = 100_000


def _rows(conn, table):
    # Names come exclusively from the fixed reader functions below.
    rows = conn.execute(f'SELECT * FROM "{table}"').fetchmany(MAX_ROWS + 1)
    if len(rows) > MAX_ROWS:
        raise PermanentStoreError('API source row budget exceeded')
    return [dict(row) for row in rows]


def _responses(conn):
    state = {'responses': {}, 'conversations': {}, 'keys': {}}
    for row in _rows(conn, 'responses'):
        state['responses'][row['response_id']] = {
            'data': json.loads(row['data']), 'accessed_at': row['accessed_at']}
    for row in _rows(conn, 'conversations'):
        state['conversations'][row['name']] = row['response_id']
    for row in _rows(conn, 'response_keys'):
        state['keys'][row['request_key']] = {
            'fingerprint': row['fingerprint'], 'created_at': row['created_at'],
            'model': json.loads(row['model_json']) if row.get('model_json') is not None else None,
            'settled_at': row.get('settled_at'), 'response_id': row.get('response_id'),
            'output_order': {}}
    for row in _rows(conn, 'response_admissions'):
        key = state['keys'].get(row['request_key'])
        if key is None:
            raise PermanentStoreError('Orphan API admission identity')
        key['admission'] = row['admission_id']
    for row in _rows(conn, 'response_output_order'):
        key = state['keys'].get(row['request_key'])
        if key is None:
            raise PermanentStoreError('Orphan API output identity')
        key['output_order'][row['item_id']] = row['output_index']
    return state


def _runs(conn):
    rows = []
    for row in _rows(conn, 'run_idempotency'):
        status = json.loads(row['status_json'])
        if not isinstance(status, dict):
            raise PermanentStoreError('Invalid API run status')
        rows.append({
            'scope': row['scope'], 'key': row['idempotency_key'],
            'fingerprint': row['fingerprint'], 'run_id': row['run_id'], 'status': status,
            'owner_pid': row.get('owner_pid', 0), 'owner_started': row.get('owner_started', 0),
            'retention_until': row.get('retention_until', 0),
            'acknowledged_at': row.get('acknowledged_at'),
            'created_at': row['created_at'], 'updated_at': row['updated_at']})
    return {'rows': rows}


READERS = {'responses': ('api.responses.v1', _responses), 'runs': ('api.runs.v1', _runs)}


def read_sealed_source(source: Path, digest: str, kind: str):
    """Inspect only an explicitly named, complete standalone migration artifact."""
    if source.is_symlink() or not source.is_file():
        raise PermanentStoreError('API migration requires a regular sealed source')
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise PermanentStoreError('API source byte budget exceeded')
    if any(Path(str(source) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise PermanentStoreError('API migration requires a checkpointed standalone snapshot')
    before = source.read_bytes()
    if hashlib.sha256(before).hexdigest() != digest:
        raise PermanentStoreError('API source digest mismatch')
    key, reader = READERS[kind]
    try:
        conn = sqlite3.connect(source.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
        try:
            conn.row_factory = sqlite3.Row
            state = reader(conn)
        finally:
            conn.close()
        # Enforce JSONB-compatible finite values before any remote publication.
        json.dumps(state, allow_nan=False)
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise PermanentStoreError('Invalid API migration source') from exc
    if source.read_bytes() != before:
        raise PermanentStoreError('API source changed during inspection')
    return key, state


def import_source(home: Path, source: Path, digest: str, kind: str):
    key, state = read_sealed_source(source, digest, kind)
    document = CPDocument(home, key, state)
    try:
        # CPDocument bootstraps under the complete metadata revision. A lost ACK
        # escapes; only acknowledged CAS contention can recompute the insert.
        observed = document.run(lambda current: current)
        if observed != state:
            raise PermanentStoreError('Existing Aurora API state differs; refusing overwrite')
    finally:
        document.close()
    return {'key': key, 'source_sha256': digest, 'imported': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--sealed-source', type=Path, required=True)
    parser.add_argument('--source-sha256', required=True)
    parser.add_argument('--kind', choices=READERS, required=True)
    args = parser.parse_args()
    print(json.dumps(import_source(args.home, args.sealed_source, args.source_sha256, args.kind)))


if __name__ == '__main__':
    main()
