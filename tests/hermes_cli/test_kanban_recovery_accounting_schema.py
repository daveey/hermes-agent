"""Nullable accounting transport columns are not evidence of transported history."""
import json
import sqlite3
from contextlib import closing

import pytest

from hermes_cli import kanban_recovery_history as history


def _board(*, uid_column=True):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, '
                 'payload TEXT, run_id INTEGER' + (', uid TEXT, origin_gateway TEXT' if uid_column else '') + ')')
    conn.execute("INSERT INTO task_events(id,task_id,kind,payload) VALUES (1,'target','blocked','{}')")
    conn.execute("INSERT INTO task_events(id,task_id,kind,payload) VALUES (2,'target','blocked','{}')")
    return conn


def test_accounting_nullable_columns_preserve_original_local_recovery():
    with closing(_board()) as conn:
        before = list(conn.iterdump())
        assert history.synced(conn) is False
        assert history.latest(conn, 'target', ('blocked',))['id'] == 2
        assert history.park_identity(conn, 'target') == 2
        assert history.stamp(conn, 'target', 'blocked', {'reason': 'same'}, None) == {'reason': 'same'}
        rows = history.events(conn, 'target', ('blocked',))
        assert history.receipt_precedes(conn, rows[0], rows[1])
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize('evidence', ['state', 'uid', 'causal'])
def test_detached_or_transport_evidence_never_falls_back_to_insertion_order(evidence):
    with closing(_board()) as conn:
        if evidence == 'state':
            conn.execute('CREATE TABLE kanban_sync_state(mode TEXT)')
            conn.execute("INSERT INTO kanban_sync_state VALUES ('off')")
        elif evidence == 'uid':
            conn.execute("UPDATE task_events SET uid='transported-original' WHERE id=1")
        else:
            conn.execute('UPDATE task_events SET payload=? WHERE id=1',
                         (json.dumps({history.META: {'identity': 'observed', 'predecessors': []}}),))
        before = list(conn.iterdump())
        assert history.synced(conn) is True
        assert history.latest(conn, 'target', ('blocked',)) is None
        assert history.park_identity(conn, 'target') is None
        assert list(conn.iterdump()) == before  # no history backfill or normalization


@pytest.mark.parametrize('uid_column', [True, False])
@pytest.mark.parametrize('payload', [
    '{"_recovery_history_v1":',
    *[json.dumps({history.META: value}) for value in (None, 'invalid', [], 1)],
])
def test_malformed_causal_evidence_never_becomes_local(payload, uid_column):
    with closing(_board(uid_column=uid_column)) as conn:
        conn.execute('UPDATE task_events SET payload=? WHERE id=1', (payload,))
        before = list(conn.iterdump())
        assert history.synced(conn) is True
        assert history.latest(conn, 'target', ('blocked',)) is None
        assert history.park_identity(conn, 'target') is None
        assert list(conn.iterdump()) == before


def test_preaccounting_local_schema_stays_local():
    with closing(_board(uid_column=False)) as conn:
        assert history.synced(conn) is False
        assert history.park_identity(conn, 'target') == 2
