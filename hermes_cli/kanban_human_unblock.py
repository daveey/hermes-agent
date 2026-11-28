"""Typed canonical human unblock: immutable intent, historical ACK, ordinary pull. [daveey]

No local task mutation or event-history inference is resolution authority. This
journal survives task deletion; an unknown delivery always reuses its first wire.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid

from hermes_cli import kanban_db_sync as sync
from hermes_cli.kanban_db_connect import write_txn

KIND = 'unblock_human'
TABLE = 'kanban_human_unblock_commands1'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


class Unsupported(Exception):
    """The serving Board positively advertises no human_unblock1 (an old Board)."""


def supported(hub, board):
    """Board capability negotiation; transport/auth failure raises, never downgrades.

    True only for human_unblock == 1. A well-formed capability without the field is an
    old Board (False). Anything else (malformed body, unknown version) fails closed.
    """
    value = hub.decision_retain_capability(board)
    if not isinstance(value, dict) or type(value.get('decision_retain')) is not int:
        raise ValueError('Board capability unavailable or malformed')
    if 'human_unblock' not in value:
        return False
    if type(value['human_unblock']) is not int or value['human_unblock'] != 1:
        raise ValueError('Board human_unblock capability version not understood')
    return True


def preflight(hub, board, task):
    """Bounded authenticated private read; unavailable never means unresolved."""
    value = hub.human_block_preflight(board, task)
    if (not isinstance(value, dict) or value.get('protocol') != 'human_unblock1'
            or value.get('task') != task or value.get('home') != hub.ident.gateway
            or type(value.get('expected_revision')) is not int or value['expected_revision'] < 1
            or not isinstance(value.get('expected_identity'), str)
            or not re.fullmatch('[a-f0-9]{32}:[a-f0-9]{32}', value['expected_identity'])
            or value.get('operation_prefix') != 'human1:' + value['expected_identity'].split(':')[0] + ':'
            or value.get('resolution') not in ('resolved', 'unresolved')):
        raise ValueError('canonical human-block preflight unavailable or mismatched')
    return value


def install(conn):
    conn.execute(f'CREATE TABLE IF NOT EXISTS {TABLE} ('
                 'op_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, board TEXT NOT NULL, gateway TEXT NOT NULL, '
                 'identity TEXT NOT NULL, request_json TEXT NOT NULL, request_sha256 TEXT NOT NULL, '
                 'reason_json TEXT, delivery_state TEXT NOT NULL, result_json TEXT, '
                 'UNIQUE(board,gateway,task_id,identity))')
    for operation in ('UPDATE', 'DELETE'):
        columns = (' OF op_id,task_id,board,gateway,identity,request_json,request_sha256,reason_json'
                   if operation == 'UPDATE' else '')
        conn.execute(f'CREATE TRIGGER IF NOT EXISTS {TABLE}_{operation.lower()} BEFORE {operation}{columns} ON {TABLE} '
                     "BEGIN SELECT RAISE(ABORT,'immutable human unblock command'); END")
    conn.execute(f'CREATE TRIGGER IF NOT EXISTS {TABLE}_insert BEFORE INSERT ON {TABLE} '
                 f'WHEN EXISTS(SELECT 1 FROM {TABLE} WHERE op_id=NEW.op_id OR '
                 '(board=NEW.board AND gateway=NEW.gateway AND task_id=NEW.task_id AND identity=NEW.identity)) '
                 "BEGIN SELECT RAISE(ABORT,'immutable human unblock command'); END")
    conn.execute(f'CREATE TRIGGER IF NOT EXISTS {TABLE}_result BEFORE UPDATE OF result_json ON {TABLE} '
                 'WHEN OLD.result_json IS NOT NULL AND NEW.result_json IS NOT OLD.result_json '
                 "BEGIN SELECT RAISE(ABORT,'immutable human unblock result'); END")


def command(conn, op_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone():
        return None
    row = conn.execute(f'SELECT * FROM {TABLE} WHERE op_id=?', (op_id,)).fetchone()
    return dict(row) if row else None


def pending(conn, task):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone():
        return None
    row = conn.execute(f"SELECT * FROM {TABLE} WHERE task_id=? AND delivery_state IN ('pending','unknown') ORDER BY rowid LIMIT 1",
                       (task,)).fetchone()
    return dict(row) if row else None


def freeze(conn, board, gateway, task, snapshot, reason, guard):
    """Capture once under the primary writer; no network until COMMIT."""
    if conn.in_transaction:
        raise ValueError('human unblock requires outermost command capture')
    with write_txn(conn):
        install(conn)
        guard(conn)
        old = pending(conn, task)
        if old:
            return old
        # A definitive refusal ends only that command. A later explicit CLI
        # invocation may capture current premises, even on the same incarnation.
        # A successful command is reused only while the private observation still
        # attests resolution; a fresh hold requires a fresh explicit command.
        old = conn.execute(f'SELECT op_id FROM {TABLE} WHERE board=? AND gateway=? AND task_id=? '
                           "AND json_extract(request_json,'$.expected_identity')=? AND delivery_state='applied' "
                           'ORDER BY rowid DESC LIMIT 1',
                           (board, gateway, task, snapshot['expected_identity'])).fetchone()
        if old and snapshot['resolution'] == 'resolved':
            return command(conn, old[0])
        op_id = snapshot['operation_prefix'] + str(uuid.uuid4())
        wire = dict(client_op_id=op_id, op=KIND, task=task, expected_revision=snapshot['expected_revision'],
                    expected_identity=snapshot['expected_identity'])
        text = canonical(wire)
        conn.execute(f'INSERT INTO {TABLE} (op_id,task_id,board,gateway,identity,request_json,request_sha256,reason_json,delivery_state) '
                     "VALUES (?,?,?,?,?,?,?,?,'pending')",
                     (op_id, task, board, gateway, snapshot['expected_identity'] + ':' + op_id, text,
                      hashlib.sha256(text.encode()).hexdigest(), canonical(reason) if reason else None))
        conn.execute('INSERT INTO kanban_sync_outbox '
                     '(op_id,table_name,row_uid,op,fields,hlc,created_at) VALUES (?,?,?,?,?,\'\',?)',
                     (op_id, 'tasks', task, KIND, text, int(time.time() * 1000)))
        return command(conn, op_id)


def frozen_wire(row):
    wire = json.loads(row['fields']) if isinstance(row['fields'], str) else row['fields']
    if (not isinstance(wire, dict) or wire.get('op') != KIND or wire.get('task') != row['row_uid']
            or wire.get('client_op_id') != row['op_id']):
        raise ValueError('human unblock outbox mismatch')
    return wire


def outbound(conn, row):
    wire = frozen_wire(row)
    old = command(conn, row['op_id'])
    if (not old or old['request_json'] != canonical(wire)
            or hashlib.sha256(old['request_json'].encode()).hexdigest() != old['request_sha256']
            or old['delivery_state'] == 'rejected'):
        raise ValueError('human unblock lost immutable custody')
    return wire


def record_result(conn, row, result, *, final=False):
    old = command(conn, row['op_id'])
    if not old or result.get('client_op_id') != old['op_id']:
        raise ValueError('human unblock result identity mismatch')
    if old['result_json'] is not None:
        return 'deferred'
    status = result.get('status')
    from hermes_cli.kanban_sync_compat import transient_rejection
    if status == 'rejected' and not final and transient_rejection(result):
        status = 'unknown'
    if status not in ('applied', 'rejected'):
        conn.execute(f"UPDATE {TABLE} SET delivery_state='unknown' WHERE op_id=?", (old['op_id'],))
        conn.execute('UPDATE kanban_sync_outbox SET retry_after=?,attempts=attempts+1 WHERE op_id=?',
                     (int(time.time()) + 30, old['op_id']))
        return 'deferred'
    # Keep the original outcome, not reconstructed current task/history fields.
    conn.execute(f'UPDATE {TABLE} SET delivery_state=?,result_json=? WHERE op_id=?',
                 (status, canonical(result), old['op_id']))
    if status == 'applied':
        if old['reason_json'] is not None:
            from hermes_cli import kanban_db as kb
            author, body = json.loads(old['reason_json'])
            kb.add_comment(conn, old['task_id'], author, body)
        conn.execute('DELETE FROM kanban_sync_outbox WHERE op_id=?', (old['op_id'],))
    else:
        conn.execute("UPDATE kanban_sync_outbox SET state='rejected',last_error=? WHERE op_id=?",
                     (str(result.get('reason'))[:500], old['op_id']))
    return status


def execute(conn, task, *, reason=None, guard):
    """CLI-only primary path; never call local unblock after a canonical result."""
    from hermes_cli import kanban_sync_client as client
    state = sync.sync_state(conn)
    if not state or sync.board_mode(conn) != 'primary':
        raise ValueError('typed human unblock requires a canonical primary Board')
    hub = client.Hub(client.load_identity(), deadline=time.monotonic() + 90)
    board = state['board_id']
    try:
        owned = pending(conn, task)
        if not owned:
            # Only a fresh request negotiates: a frozen typed command is never downgraded.
            if not supported(hub, board):
                raise Unsupported('Board lacks human_unblock1')
            client.push(conn, hub, board, hub.ident.gateway, primary=True)
            client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
            snapshot = preflight(hub, board, task)
            owned = freeze(conn, board, hub.ident.gateway, task, snapshot, reason, guard)
        if owned['board'] != board or owned['gateway'] != hub.ident.gateway:
            raise ValueError('frozen human unblock belongs to another Board or gateway')
        with write_txn(conn):
            guard(conn)
            conn.execute('UPDATE kanban_sync_outbox SET retry_after=NULL WHERE op_id=?', (owned['op_id'],))
        client.push(conn, hub, board, hub.ident.gateway, primary=True)
        owned = command(conn, owned['op_id'])
        if owned['result_json'] is None:
            raise ValueError('human unblock delivery unknown; retry reuses original command')
        result = json.loads(owned['result_json'])
        if result['status'] != 'applied':
            raise ValueError('canonical human unblock refused: ' + str(result.get('reason')))
        client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
        return result
    except client.Resync as exc:
        raise ValueError('canonical human unblock observation unavailable; frozen command retained') from exc
    finally:
        hub.close()
