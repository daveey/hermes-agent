"""Core-owned observational governor evidence, distinct from dispatch receipts.

Observers never initialize a board, run a dispatcher, alter owners, or append
history. Native ownership/lifecycle fences and monotonic task generations bind
both publication and consumption. Synced scopes additionally need a complete,
authenticated task cut. No network runs while a SQLite transaction is held.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import math
import sqlite3
import time

from hermes_cli import kanban_governor_canonical as canonical
from hermes_cli import kanban_governor_revision as revision
from hermes_cli.kanban_governor_rules import observe_rows

VERSION = 1
PRODUCER = 'hermes_cli.kanban_governors.observation'
TTL_SECONDS = 180


def _mode(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'kanban_sync_state' not in tables:
        return None
    rows = conn.execute('SELECT board_id,gateway_id,mode,cursor,applying FROM kanban_sync_state').fetchall()
    if len(rows) > 1:
        raise ValueError('ambiguous canonical board identity')
    return tuple(rows[0]) if rows else None


def _path(board, path):
    from hermes_cli import kanban_db as kb
    from pathlib import Path
    expected = kb.board_own_db_path(board).resolve(strict=True)
    if Path(path).resolve(strict=True) != expected:
        raise ValueError('foreign or relocated governor board path')
    return expected


def open_reader(path):
    """Native observational reader: no creation, migration, recovery or writes."""
    from hermes_cli.kanban_dispatch_owner import connect_with_identity
    return connect_with_identity(path, existing_only=True, generation_only=True, read_only=True,
                                 isolation_level=None, timeout=.25)


@contextmanager
def _reader(path, board):
    from hermes_cli.kanban_dispatch_owner import connection_db_path, owner_binding, read_metadata
    from hermes_cli.kanban_db_connect import _dispatch_tick_lock
    from hermes_cli import kanban_db as kb

    path = _path(board, path)
    conn = open_reader(path)
    try:
        with _dispatch_tick_lock(path, create_parent=False) as held:
            if not held:
                raise ValueError('governor observation owner fence unavailable')
            connection_db_path(conn)
            meta = read_metadata(kb.board_metadata_path(board))
            if meta.get('archived') or board != kb.DEFAULT_BOARD and not meta:
                raise ValueError('governor observation board archived or missing')
            binding = owner_binding(path)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            generation = revision.read(conn)
            inode = list(conn._dispatch_identity)
            yield conn, dict(path=str(path), inode=inode, **binding, **generation)
            conn.rollback()
            # A separate ingress writer need not acquire the dispatch lock. A
            # fresh reader generation catches its commit, including A→B→A.
            if revision.read(conn) != generation or owner_binding(path) != binding:
                raise ValueError('governor source changed during observation')
            connection_db_path(conn)
    finally:
        conn.close()


def _capture(path, board, hub, build):
    from hermes_cli.kanban_lanes_sources import read_view
    from hermes_cli.kanban_governor_source import qualify

    # Determine sync identity without retaining a SQL snapshot over HTTP.
    with _reader(path, board) as (conn, _):
        mode = _mode(conn)
    cut = canonical.read(hub, board) if mode and mode[2] != 'off' else None
    options = dict(board=board, gateway=hub.ident.gateway,
                   head=cut.head if cut else None, expected=cut.rows if cut else None)
    with _reader(path, board) as (conn, binding):
        if _mode(conn) != mode:
            raise ValueError('canonical source mode changed')
        native_binding = dict(binding)
        with read_view(conn, local=cut is None, native_reader=True) as evidence:
            rows, selected = qualify(conn, evidence, **options)
            binding['selected_source'] = selected
            if cut is not None:
                binding.update(canonical_incarnation=cut.incarnation, canonical_principal=cut.principal, feed_revision=cut.head)
            else:
                binding.update(canonical_incarnation=binding['incarnation'], feed_revision=None)
            binding.update(gateway=hub.ident.gateway, board=board)
            counts = Counter(row['status'] for row in rows)
            result = build(binding, dict(sorted(counts.items())), rows)
    if cut is not None and canonical.read(hub, board) != cut:
        raise ValueError('canonical cut changed before publication or consumption')
    with _reader(path, board) as (conn, final_binding):
        if final_binding != native_binding or _mode(conn) != mode:
            raise ValueError('governor source changed before publication or consumption')
        with read_view(conn, local=cut is None, native_reader=True) as evidence:
            final_rows, final_selected = qualify(conn, evidence, **options)
            if final_rows != rows or final_selected != selected:
                raise ValueError('selected governor source changed before publication or consumption')
    return result


def _document(binding, counts, rows, stamp):
    open_rows = [r for r in rows if r['status'] not in ('done', 'archived')]
    return dict(version=VERSION, producer=PRODUCER, producer_version=VERSION,
                kind='observed_open_work' if open_rows else 'no_open_work',
                binding=binding, status_census=counts, task_count=len(rows), open_count=len(open_rows),
                task_cut=[[r['id'], r['status'], r.get('sync_version'), r['assignee']] for r in rows],
                sampled_at=stamp, expires_at=stamp + TTL_SECONDS,
                rule_observations=observe_rows(open_rows), globals_observed=[],
                task_charges=None if open_rows else 0)


@contextmanager
def _transport(hub):
    if hub is not None:
        yield hub
        return
    from hermes_cli.kanban_sync_client import Hub, load_identity
    owned = Hub(load_identity(), timeout=2)
    try:
        yield owned
    finally:
        owned.close()


def sample(path, *, board, hub=None, now=None):
    """Publish one observation after revalidating custody and canonical census."""
    stamp = time.time() if now is None else now
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
        raise ValueError('invalid governor sample time')
    with _transport(hub) as transport:
        return _capture(path, board, transport, lambda binding, counts, rows: _document(binding, counts, rows, stamp))


def observation_age(doc, *, now=None):
    """Check the fixed source lifetime without I/O or renewing timestamps."""
    now = time.time() if now is None else now
    if not isinstance(doc, dict) or type(doc.get('version')) is not int or doc['version'] != VERSION:
        raise ValueError('missing or incompatible governor observation')
    stamp, expires = doc.get('sampled_at'), doc.get('expires_at')
    if (type(stamp) not in (int, float) or type(expires) not in (int, float) or
            not math.isfinite(stamp) or not math.isfinite(expires) or
            expires != stamp + TTL_SECONDS or not stamp <= now <= expires):
        raise ValueError('stale, future or malformed governor observation')
    return now - stamp


def consume(path, doc, *, board, hub=None, now=None):
    """Revalidate the current source, not a filesystem sidecar or a cached digest.

    Re-evaluating the small pure rule set also prevents an input document from
    claiming an unobserved pass. Returned timestamps are the original sample's.
    """
    age = observation_age(doc, now=now)
    stamp = doc['sampled_at']
    def validate(binding, counts, rows):
        expected = _document(binding, counts, rows, stamp)
        # JSON type semantics matter: bool==int must not qualify a forged cut.
        import json
        if json.dumps(doc, sort_keys=True, allow_nan=False) != json.dumps(expected, sort_keys=True, allow_nan=False):
            raise ValueError('governor observation custody or canonical cut changed')
        return {**expected, 'available': True, 'age_s': age}

    with _transport(hub) as transport:
        return _capture(path, board, transport, validate)
