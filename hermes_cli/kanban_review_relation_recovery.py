"""Durable, inert review evidence during destructive replica rebuilds.

A checkpoint is an unfinished-rebuild marker, never approval authority. Retain it
until an advertised canonical snapshot actually covers every known obligation.
"""
from __future__ import annotations

import hashlib
import json
import os

from hermes_cli import kanban_review_relation_sync as reviews


def marker(path):
    return path.with_name(path.name + '.review-rebuild.json')


def rows(conn):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: [dict(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY uid')]
            if table in present else [] for table in reviews.TABLES}


def _change(table, row):
    return reviews.remote(dict(table=table, uid=row.get('uid'), op='upsert', fields=row))


def _validate(data, board):
    if (not isinstance(data, dict) or set(data) != {'version', 'board', 'gateway', 'stop_unfreeze', 'rows', 'sha256'}
            or type(data['version']) is not int or data['version'] != 1 or data['board'] != board
            or not isinstance(data['gateway'], str) or not data['gateway']
            or type(data['stop_unfreeze']) is not bool or not isinstance(data['rows'], dict)
            or set(data['rows']) != set(reviews.TABLES)):
        raise reviews.ReviewRelationConflict('review rebuild checkpoint incompatible board/format')
    if data['sha256'] != _digest(data):
        raise reviews.ReviewRelationConflict('review rebuild checkpoint checksum mismatch')
    for table, records in data['rows'].items():
        if not isinstance(records, list):
            raise reviews.ReviewRelationConflict('review rebuild checkpoint malformed rows')
        seen = set()
        for row in records:
            if not isinstance(row, dict):
                raise reviews.ReviewRelationConflict('review rebuild checkpoint malformed row')
            ch = _change(table, row)
            if ch.uid in seen:
                raise reviews.ReviewRelationConflict('review rebuild checkpoint duplicate row')
            seen.add(ch.uid)
    return data


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise reviews.ReviewRelationConflict('review rebuild checkpoint duplicate key')
        result[key] = value
    return result


def _digest(data):
    # Corruption detection, not authentication: local state is trusted like the
    # replica DB itself. Consumers must still authenticate canonical run verdicts.
    body = {k: v for k, v in data.items() if k != 'sha256'}
    return hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode('utf-8')).hexdigest()


def load(path, board):
    try:
        text = marker(path).read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return None
    try:
        return _validate(json.loads(text, object_pairs_hook=_object), board)
    except (ValueError, RecursionError) as exc:
        raise reviews.ReviewRelationConflict('review rebuild checkpoint invalid') from exc


def restore(conn, data):
    if data is None:
        return
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli.kanban_db_connect import write_txn
    # The cursor belongs to the same serialized writer as restoration. A pooled
    # reader must not overwrite a newer puller's cursor with a pre-lock value.
    with write_txn(conn):
        state = sync.sync_state(conn) or {}
        if state.get('board_id') != data['board'] or state.get('gateway_id') != data['gateway']:
            raise reviews.ReviewRelationConflict('review rebuild checkpoint foreign local identity')
        # Native nested apply retains its savepoint/rollback and pull-only guards;
        # only this outer transaction makes both the evidence and cursor durable.
        changes = [_change(table, row) for table in reviews.TABLES for row in data['rows'][table]]
        cursor = int(state.get('cursor') or 0)
        sync.apply_remote_changes(conn, changes, new_cursor=cursor, board=data['board'],
                                  observers=False, allow_nested=True)


def _fsync_directory(path):
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(conn, path, board, *, stop_unfreeze):
    old = load(path, board)
    restore(conn, old)
    from hermes_cli import kanban_db_sync as sync
    state = sync.sync_state(conn) or {}
    data = dict(version=1, board=board, gateway=state.get('gateway_id'),
                stop_unfreeze=stop_unfreeze or bool(old and old['stop_unfreeze']),
                rows=rows(conn))
    if not any(data['rows'].values()) and old is None:
        return
    data['sha256'] = _digest(data)
    _validate(data, board)
    target = marker(path)
    temp = target.with_name(target.name + f'.{os.getpid()}.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(target)
    _fsync_directory(target)


def finish(path):
    marker(path).unlink(missing_ok=True)
    _fsync_directory(marker(path))


class Coverage:
    """Canonical observations, not restored local presence, certify recovery."""

    def __init__(self, conn):
        self.pending = {(table, row['uid']): row for table, records in rows(conn).items() for row in records}

    def observe(self, conn, table, records):
        for row in records:
            _change(table, row)
            key = (table, row['uid'])
            old = self.pending.get(key)
            if old is None:
                continue
            immutable = reviews.BINDINGS[table]
            if table == reviews.TABLES[2] and old['outcome'] is not None:
                immutable = (*immutable, *reviews.SEAL)
            if (row['version'] < old['version']
                    or any(not reviews._same(old[k], row[k]) for k in immutable)
                    or (row['version'] == old['version'] and any(
                        not reviews._same(old[k], row[k]) for k in reviews.columns(table)))):
                raise reviews.ReviewRelationConflict('review snapshot coverage conflicts with retained evidence')
            local = conn.execute(f'SELECT * FROM {table} WHERE uid=?', (row['uid'],)).fetchone()
            if local is None or any(not reviews._same(local[k], row[k]) for k in reviews.columns(table)):
                raise reviews.ReviewRelationConflict('review snapshot coverage not materialized; checkpoint retained')
            del self.pending[key]

    def require_complete(self):
        if self.pending:
            raise reviews.ReviewRelationConflict('review snapshot coverage missing retained obligations')
