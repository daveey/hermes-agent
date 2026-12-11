"""Delivery recovery and timeout use single-request terminal transitions."""
import sqlite3

import pytest

from cron import delivery_queue as queue
from cron.storage.connection import Connection
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


def test_timeout_pending_is_deferred_and_inflight_is_never_replayed(remote_queue):
    _, requests = remote_queue
    queue.enqueue('pending', {'id': 'job'}, 'secret')
    requests.clear()
    assert queue._terminalize_wait_timeout('pending') == ''
    assert [path for _, path, _ in requests] == ['/exec']
    assert queue.claim_next()['execution_id'] == 'pending'
    requests.clear()
    assert 'outcome is unknown' in queue._terminalize_wait_timeout('pending')
    assert [path for _, path, _ in requests] == ['/exec']
    assert queue.get_status('pending')['content'] == ''
    assert queue.claim_next() is None


def test_recovery_batches_all_rows_with_retention(remote_queue, monkeypatch):
    _, requests = remote_queue
    for eid in ('a', 'b'):
        queue.enqueue(eid, {'id': 'job'}, 'secret')
        assert queue.claim_next()['execution_id'] == eid
    monkeypatch.setattr(queue, '_PROCESS_ID', 'replacement')
    monkeypatch.setattr(queue, '_owner_is_live', lambda *_: False)
    monkeypatch.setattr('cron.delivery_outcome.settle_quietly', lambda *_: None)
    requests.clear()
    assert queue.recover_abandoned() == 2
    assert [path for _, path, _ in requests] == ['/exec', '/exec']
    assert queue.get_status('a')['status'] == 'unknown'
    assert queue.get_status('b')['content'] == ''


def test_recovery_rejects_owner_changed_after_observation(remote_queue, monkeypatch):
    queue.enqueue('adopted', {'id': 'job'}, 'secret')
    queue.claim_next()
    monkeypatch.setattr(queue, '_PROCESS_ID', 'replacement')
    original = Connection._post
    changed = False

    def interleave(client, path, payload, **kwargs):
        nonlocal changed
        result = original(client, path, payload, **kwargs)
        if path == '/exec' and payload.get('read_only') and not changed:
            changed = True
            original(client, '/exec', {'statements': [{'sql':
                "UPDATE deliveries SET owner_process_id='new-owner' WHERE execution_id='adopted'"}]})
        return result

    monkeypatch.setattr(Connection, '_post', interleave)
    monkeypatch.setattr(queue, '_owner_is_live', lambda *_: False)
    assert queue.recover_abandoned() == 0
    assert queue.get_status('adopted')['status'] == 'delivering'


@pytest.mark.parametrize('operation', ['recover', 'timeout'])
def test_failed_retention_rolls_back_terminalization(remote_queue, monkeypatch, operation):
    queue.enqueue('rollback', {'id': 'job'}, 'secret')
    queue.claim_next()
    monkeypatch.setattr(queue, '_PROCESS_ID', 'replacement')
    monkeypatch.setattr(queue, '_owner_is_live', lambda *_: False)
    monkeypatch.setattr(queue, '_terminal_prune_statements',
                        lambda: [('DELETE FROM missing_retention_table', ())])
    with pytest.raises(sqlite3.OperationalError, match='missing_retention_table'):
        if operation == 'recover':
            queue.recover_abandoned()
        else:
            queue._terminalize_wait_timeout('rollback')
    row = queue.get_status('rollback')
    assert row['status'] == 'delivering'
    assert row['content'] == 'secret'
    assert row['finished_at'] is None
