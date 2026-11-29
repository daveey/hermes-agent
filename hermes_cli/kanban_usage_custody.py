"""Trusted same-board local custody; retained wires never grant receipt authority. [daveey]"""
import json
import os
import sqlite3
from contextlib import contextmanager, closing
from contextvars import ContextVar

from hermes_cli.kanban_selfwork_local_source import digest
from hermes_state_runtime import RuntimeStoreError

_SINK = ContextVar('usage_custody_sink', default=None)


@contextmanager
def mirroring(live):
    token = _SINK.set(live)
    try:
        yield
    finally:
        _SINK.reset(token)


def mirror(source):
    dest = _SINK.get()
    if dest is not None:
        adopt(source, dest)


@contextmanager
def page_fence(source):
    """Live admission cannot race a replica COMMIT followed by hold publication.

    No network is inside this reservation. If the process dies after replica
    COMMIT, the next live claim reads the committed replica directly.
    """
    dest = _SINK.get()
    if dest is None or source is dest:
        yield
        return
    from hermes_cli import kanban_db as kb
    with kb.write_txn(dest, allow_nested=True):
        yield
        mirror(source)


def shadow_pending(conn, task):
    from hermes_cli import kanban_db_sync as sync
    from hermes_cli import kanban_sync_client as client
    from hermes_cli.kanban_usage_ingress_schema import pending
    if sync.board_mode(conn) == 'off':
        return False
    board = _board(conn)
    if not board:
        raise RuntimeStoreError('usage_custody_board_mismatch')
    path = client.shadow_path(board)
    if _path(path).exists():
        raise RuntimeStoreError('usage_custody_restore_pending')
    if not path.exists() or str(path.resolve()) == sync._db_key(conn):
        return False
    from hermes_cli import kanban_lockguard
    with closing(kanban_lockguard.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as source:
        source.row_factory = sqlite3.Row
        if _board(source) != _board(conn):
            raise RuntimeStoreError('usage_custody_board_mismatch')
        return bool(pending(source, task))


def _board(conn):
    from hermes_cli.kanban_db_sync import sync_state
    return (sync_state(conn) or {}).get('board_id')


def snapshot(conn, tasks=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_sync_retained'").fetchone():
        return {}
    rows = [list(r) for r in conn.execute('SELECT * FROM usage_sync_retained ORDER BY rowid')]
    if tasks is not None:
        selected = set(tasks)
        rows = [r for r in rows if r[3] in selected or json.loads(r[5]).get('fields', {}).get('task_id') in selected]
    keys = {tuple(r[:3]) for r in rows}
    diagnoses = [list(r) for r in conn.execute('SELECT * FROM usage_sync_diagnoses ORDER BY rowid') if tuple(r[:3]) in keys]
    return dict(version=1, board=_board(conn), rows=rows, diagnoses=diagnoses) if rows else {}


def restore(conn, data):
    if not data:
        return
    if data.get('version') != 1 or not data.get('board') or data['board'] != _board(conn):
        raise RuntimeStoreError('usage_custody_board_mismatch')
    from hermes_cli.kanban_usage_ingress_schema import ensure, diagnose
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn, allow_nested=True):
        ensure(conn)
        for row in data['rows']:
            origin, uid, wire_digest, task, run, wire, reason, observed = row
            value = json.loads(wire)
            if (digest(value) != wire_digest or value['origin_gateway'] != origin or value['uid'] != uid
                    or reason not in ('dependency', 'conflict', 'invalid') or type(observed) is not int):
                raise RuntimeStoreError('usage_custody_identity_invalid')
            old = conn.execute('SELECT task_id,run_uid,wire FROM usage_sync_retained WHERE origin=? AND event_uid=? AND wire_digest=?',
                               (origin, uid, wire_digest)).fetchone()
            if old is not None:
                if tuple(old) != (task, run, wire):
                    raise RuntimeStoreError('usage_custody_identity_conflict')
                if reason != 'dependency':
                    diagnose(conn, (origin, uid, wire_digest), reason, observed)
                continue  # Preserve this file's immutable first observation.
            conn.execute('INSERT INTO usage_sync_retained VALUES(?,?,?,?,?,?,?,?)', tuple(row))
        for origin, uid, wd, reason, observed in data.get('diagnoses', ()):
            diagnose(conn, (origin, uid, wd), reason, observed)
    # No source replay marker travels: only native apply on THIS file can prove
    # canonical dependencies exist and append a local replay marker.


def adopt(source, dest, tasks=None):
    if source is dest:
        return
    data = snapshot(source, tasks)
    restore(dest, data)


def adopt_existing(live, path, opener):
    """Reconcile both retained safety stores before sending any live outbox."""
    from hermes_cli import kanban_sync_quarantine as quarantine
    from hermes_cli.kanban_sync_connections import connection
    if path.exists():
        with connection(path, opener) as replica:
            adopt(replica, live)
            if quarantine.file_holds(path):
                quarantine.adopt(replica, live)


def restore_shadow(conn, path):
    from hermes_cli import kanban_sync_quarantine as quarantine
    quarantine.restore(conn, quarantine.load_rebuild(path), path)
    recover(conn, path)


def save_shadow(conn, path):
    from hermes_cli import kanban_sync_quarantine as quarantine
    quarantine.save_rebuild(conn, path)
    save_rebuild(conn, path)


def replay_dependencies(conn, cursor, board, observers, apply_page):
    from hermes_cli.kanban_db_sync import RemoteChange
    from hermes_cli.kanban_usage_ingress import classify
    from hermes_cli.kanban_usage_ingress_schema import unresolved
    # Idle polls need no writer until canonical evidence permits progress (or
    # a restrictive diagnosis). The writer rechecks everything transactionally.
    if any(reason == 'dependency' and classify(conn, RemoteChange(**json.loads(wire)))[0] != 'dependency'
           for _, _, _, wire, reason in unresolved(conn)):
        apply_page(conn, [], new_cursor=cursor, board=board, observers=observers, local_pending_wins=True)


def _path(path):
    return path.with_suffix('.usage-custody.json')


def _sync_directory(path):
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_rebuild(conn, path):
    data = snapshot(conn)
    if not data:
        return
    target = _path(path)
    temp = target.with_suffix(f'.json.{os.getpid()}.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(target)
    _sync_directory(target)  # Must finish before the caller may unlink SQLite.


def recover(conn, path):
    target = _path(path)
    try:
        data = json.loads(target.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return
    restore(conn, data)  # Commit is durable before consuming the checkpoint.
    target.unlink()
    _sync_directory(target)
