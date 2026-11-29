"""Malformed payloads preserve legacy pages and required-v2 uncertainty. [daveey]"""
from dataclasses import replace

import pytest

from hermes_cli import kanban_db_sync as sync
from hermes_cli.kanban_db_connect import connect_closing
from tests.hermes_cli import test_usage_ingress_malformed_page as pages

legacy_running = pages.legacy_running
running = pages.running
delivered = pages.delivered

# json.loads raises RecursionError without building a recursively encoded wire.
DEEP = '{"nested":' * 200_000 + '0' + '}' * 200_000


@pytest.mark.parametrize('raw', ['[]', 'null', '"x"', 'not json', DEEP],
                         ids=['array', 'null', 'string', 'invalid-json', 'deep'])
def test_legacy_payload_first_delivery_and_redelivery_progress(legacy_running, raw):
    path, binding, _ = legacy_running
    with connect_closing(path) as conn:
        run_uid = conn.execute('SELECT uid FROM task_runs WHERE id=?', (binding['run_id'],)).fetchone()[0]
        change = sync.RemoteChange(seq=1, table='task_events', uid=sync.uuid7(), op='upsert',
            fields=dict(task_id=binding['task_id'], run_uid=run_uid, kind='worker_result',
                        payload=raw, created_at=1),
            hlc='1-0000-source', version=1, origin_gateway='fixture-owner')
        for cursor in (100, 101):
            neighbor = pages._neighbor(binding['task_id'], cursor)
            sync.apply_remote_changes(conn, [change, neighbor], new_cursor=cursor, observers=False)
            rows = conn.execute('SELECT payload FROM task_events WHERE uid=?', (change.uid,)).fetchall()
            assert [r[0] for r in rows] == [raw]
            assert conn.execute('SELECT 1 FROM task_events WHERE uid=?', (neighbor.uid,)).fetchone()
            assert sync.sync_state(conn)['cursor'] == cursor
            assert not conn.execute('SELECT 1 FROM usage_sync_retained WHERE event_uid=?', (change.uid,)).fetchone()


@pytest.mark.parametrize('kind', ['worker_result', 'usage_request_observed'])
def test_v2_deep_payload_is_retained_and_neighbors_progress(delivered, kind):
    path, task, summary, changes = delivered
    original = summary if kind == 'worker_result' else next(c for c in changes if c.fields.get('kind') == kind)
    change = replace(original, uid=sync.uuid7(), fields=dict(original.fields, payload=DEEP))
    pages._retained_page(path, task, change)
