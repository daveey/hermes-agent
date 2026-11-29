"""Pull-only canonical review evidence. Mirrored rows grant no execution authority.

Portable joins deliberately have no local task/run FK: canonical pages may arrive
in any order. Conflicts abort the native page, retaining its cursor for recovery.
"""
from __future__ import annotations

import json
import re
import sqlite3


class ReviewRelationConflict(ValueError):
    """This board's exact page must remain pending; unrelated boards may sync."""


TABLES = ('kanban_review_identities', 'kanban_review_requests', 'kanban_review_attempts')
BINDINGS = {
    TABLES[0]: ('uid', 'task_id', 'tenant', 'board_authority', 'artifact_kind',
                'canonical_artifact_id', 'contract_family', 'contract_version'),
    TABLES[1]: ('uid', 'task_id', 'identity_uid', 'revision_digest', 'scope_digest', 'brief_digest',
                'brief_json', 'requesting_owner_json', 'maker_custody_json', 'requested_url', 'receipt_uid',
                'predecessor_uid', 'supersedes_uid', 'creation_event_uid', 'created_at'),
    TABLES[2]: ('uid', 'task_id', 'request_uid', 'run_uid', 'session_id', 'gateway', 'profile',
                'brief_digest', 'created_at'),
}
SEAL = ('outcome', 'completion_event_uid', 'closed_at')
ENVELOPE = ('seq', 'version', 'updated_at', 'hlc', 'origin_gateway', 'deleted_at')
NULLABLE = {'predecessor_uid', 'supersedes_uid', 'outcome', 'completion_event_uid', 'closed_at', 'deleted_at'}
INTEGERS = {'seq', 'version', 'updated_at', 'contract_version', 'created_at', 'closed_at'}
UNIQUE_KEYS = {
    TABLES[0]: (('task_id',), ('tenant', 'board_authority', 'artifact_kind', 'canonical_artifact_id', 'contract_family')),
    TABLES[1]: (('receipt_uid',), ('creation_event_uid',), ('identity_uid', 'revision_digest', 'scope_digest')),
    TABLES[2]: (('run_uid',),),
}


def columns(table):
    return (*BINDINGS[table], *(SEAL if table == TABLES[2] else ()), *ENVELOPE)


def install(conn):
    """Join ordinary sync schema installation; never call from a feed writer."""
    for table in TABLES:
        ddl = []
        for name in columns(table):
            kind = 'INTEGER' if name in INTEGERS else 'TEXT'
            required = '' if name in NULLABLE else ' NOT NULL'
            ddl.append(f'{name} {kind}{required}' + (' PRIMARY KEY' if name == 'uid' else ''))
        for key in UNIQUE_KEYS[table]:
            ddl.append(f"UNIQUE({','.join(key)})")
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({','.join(ddl)})")
        conn.execute(f'CREATE INDEX IF NOT EXISTS {table}_task ON {table}(task_id)')
        for action in ('INSERT', 'UPDATE', 'DELETE'):
            conn.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_pull_{action.lower()} BEFORE {action} ON {table} '
                         "WHEN COALESCE((SELECT applying FROM kanban_sync_state LIMIT 1),0) != 1 "
                         "BEGIN SELECT RAISE(ABORT,'review relation is pull-only'); END")
        immutable = ' OR '.join(f'NEW.{name} IS NOT OLD.{name}' for name in BINDINGS[table])
        if table == TABLES[2]:
            immutable += ' OR (OLD.outcome IS NOT NULL AND (' + ' OR '.join(
                f'NEW.{name} IS NOT OLD.{name}' for name in SEAL) + '))'
        immutable += ' OR NEW.deleted_at IS NOT NULL'
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_immutable BEFORE UPDATE ON {table} WHEN {immutable} '
                     "BEGIN SELECT RAISE(ABORT,'review relation immutable'); END")
        # BEFORE INSERT also fires for OR REPLACE when recursive_triggers is off.
        keys = (('uid',), *UNIQUE_KEYS[table])
        collisions = ' OR '.join('(' + ' AND '.join(f'{k}=NEW.{k}' for k in key) + ')' for key in keys)
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} '
                     f'WHEN EXISTS(SELECT 1 FROM {table} WHERE {collisions}) '
                     "BEGIN SELECT RAISE(ABORT,'review relation immutable'); END")
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} '
                     "BEGIN SELECT RAISE(ABORT,'review relation immutable'); END")
    conn.execute(f'CREATE INDEX IF NOT EXISTS review_request_identity ON {TABLES[1]}(identity_uid)')
    conn.execute(f'CREATE INDEX IF NOT EXISTS review_attempt_request ON {TABLES[2]}(request_uid)')


def _validate(ch):
    if ch.op != 'upsert':
        raise ReviewRelationConflict('review relation delete refused')
    fields = ch.fields
    if not isinstance(fields, dict) or set(fields) != set(columns(ch.table)):
        raise ReviewRelationConflict('review relation incomplete or unknown fields')
    for key, value in fields.items():
        if value is None and key in NULLABLE:
            continue
        if key in INTEGERS:
            valid = type(value) is int and 0 <= value <= 9223372036854775807
        else:
            valid = _text(value)
        if not valid:
            raise ReviewRelationConflict(f'review relation invalid {key}')
    if fields['uid'] != ch.uid or fields['version'] != ch.version or fields['version'] < 1:
        raise ReviewRelationConflict('review relation envelope identity conflict')
    if fields['deleted_at'] is not None:
        raise ReviewRelationConflict('review relation delete refused')
    if ch.table == TABLES[0]:
        if (fields['artifact_kind'] not in ('pull_request', 'artifact')
                or fields['contract_family'] != 'exact-head-independent-v1' or fields['contract_version'] != 1):
            raise ReviewRelationConflict('review relation unsupported contract')
    for name in ('scope_digest', 'brief_digest', 'revision_digest'):
        if name in fields:
            pattern = r'(?:[0-9a-f]{40}|[0-9a-f]{64})' if name == 'revision_digest' else r'[0-9a-f]{64}'
            if not re.fullmatch(pattern, fields[name]):
                raise ReviewRelationConflict(f'review relation invalid {name}')
    for name in ('brief_json', 'requesting_owner_json', 'maker_custody_json'):
        if name in fields:
            try:
                value = json.loads(fields[name], parse_constant=_invalid_constant, object_pairs_hook=_unique_object)
            except (ValueError, RecursionError) as exc:
                raise ReviewRelationConflict(f'review relation invalid {name}') from exc
            if not isinstance(value, dict):
                raise ReviewRelationConflict(f'review relation invalid {name}')
    if ch.table == TABLES[2]:
        sealed = [fields[k] is not None for k in SEAL]
        if any(sealed) and not all(sealed):
            raise ReviewRelationConflict('review relation incomplete terminal seal')
    return fields


def _same(left, right):
    # Type preserving: SQLite/Python numeric coercion is not wire equality.
    return type(left) is type(right) and left == right


def _text(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        return len(value.encode('utf-8')) <= 1024 * 1024
    except UnicodeEncodeError:
        return False


def remote(change):
    """Do not coerce malformed canonical versions/identifiers into valid rows."""
    from hermes_cli.kanban_db_sync import RemoteChange
    try:
        fields = change['fields']
        ch = RemoteChange(seq=change.get('seq', 0), table=change['table'], uid=change['uid'], op=change['op'],
                          fields=fields, version=fields['version'], hlc=change.get('hlc', ''),
                          origin_gateway=change.get('origin_gateway', ''), client_op_id=change.get('client_op_id'))
    except (KeyError, TypeError) as exc:
        raise ReviewRelationConflict('review relation malformed feed envelope') from exc
    _validate(ch)
    return ch


def _invalid_constant(value):
    raise ReviewRelationConflict('review relation invalid JSON constant')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReviewRelationConflict('review relation duplicate JSON key')
        result[key] = value
    return result


def _bindings(conn, table, fields):
    if table == TABLES[1]:
        _parent(conn, TABLES[0], fields['identity_uid'], fields['task_id'])
    elif table == TABLES[2]:
        _parent(conn, TABLES[1], fields['request_uid'], fields['task_id'], fields['brief_digest'])
    if table == TABLES[0]:
        mismatch = conn.execute(f'SELECT 1 FROM {TABLES[1]} WHERE identity_uid=? AND task_id!=? LIMIT 1',
                                (fields['uid'], fields['task_id'])).fetchone()
    elif table == TABLES[1]:
        mismatch = conn.execute(f'SELECT 1 FROM {TABLES[2]} WHERE request_uid=? '
                                'AND (task_id!=? OR brief_digest!=?) LIMIT 1',
                                (fields['uid'], fields['task_id'], fields['brief_digest'])).fetchone()
    else:
        mismatch = None
    if mismatch:
        raise ReviewRelationConflict('review relation cross-row binding conflict')


def _parent(conn, table, uid, task, brief=None):
    parent = conn.execute(f'SELECT * FROM {table} WHERE uid=?', (uid,)).fetchone()
    if parent and (parent['task_id'] != task or (brief is not None and parent['brief_digest'] != brief)):
        raise ReviewRelationConflict('review relation cross-row binding conflict')


def apply(conn, ch):
    """Called only inside normal atomic native page/applying context; returns changed."""
    fields = _validate(ch)
    old = conn.execute(f'SELECT * FROM {ch.table} WHERE uid=?', (ch.uid,)).fetchone()
    if old:
        if any(not _same(old[key], fields[key]) for key in BINDINGS[ch.table]):
            raise ReviewRelationConflict('review relation immutable binding conflict')
        if ch.table == TABLES[2] and old['outcome'] is not None and fields['outcome'] is not None:
            if any(not _same(old[key], fields[key]) for key in SEAL):
                raise ReviewRelationConflict('review relation immutable terminal seal')
        if fields['version'] < old['version']:
            return False
        if fields['version'] == old['version']:
            if any(not _same(old[key], fields[key]) for key in columns(ch.table)):
                raise ReviewRelationConflict('review relation equal-version conflict')
            return False
        if ch.table == TABLES[2] and old['outcome'] is not None:
            if any(not _same(old[key], fields[key]) for key in SEAL):
                raise ReviewRelationConflict('review relation immutable terminal seal')
    _bindings(conn, ch.table, fields)
    try:
        if old:
            updates = [key for key in columns(ch.table) if key not in BINDINGS[ch.table]]
            conn.execute(f"UPDATE {ch.table} SET {','.join(k+'=?' for k in updates)} WHERE uid=?",
                         [fields[k] for k in updates] + [ch.uid])
        else:
            names = columns(ch.table)
            conn.execute(f"INSERT INTO {ch.table} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
                         [fields[k] for k in names])
    except sqlite3.IntegrityError as exc:
        # Alternate unique keys and SQL immutable guards share the same typed
        # page refusal/backoff as the explicit Python binding checks above.
        raise ReviewRelationConflict('review relation unique/immutable SQL conflict') from exc
    return True


def retained(conn):
    """A destructive legacy replica rebuild cannot drop known obligations."""
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return any(table in present and conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in TABLES)
