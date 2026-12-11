"""Remote claims commit before any send without a retained CP transaction."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron import delivery_queue as queue
from persistence.core.errors import StoreUnavailable
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue


def test_enqueue_is_one_atomic_batch_and_preserves_existing_payload(remote_queue):
    _, requests = remote_queue
    first = queue.enqueue('enqueue-once', {'id': 'original'}, 'first')
    assert [path for _, path, _ in requests] == ['/exec']
    assert len(requests[0][2]['statements']) == 4  # writer lock + insert + two reads
    requests.clear()
    second = queue.enqueue('enqueue-once', {'id': 'replacement'}, 'second')
    assert second == first
    assert second['content'] == 'first'
    assert [path for _, path, _ in requests] == ['/exec']


def test_enqueue_tombstone_never_recreates_delivery(remote_queue):
    from cron.storage import run_one

    with queue._transaction() as conn:
        run_one(conn, "INSERT INTO delivery_tombstones "
                "(execution_id, terminal_status, finished_at) VALUES (?, ?, ?)",
                ('retired', 'delivered', '2026-12-01T00:00:00+00:00'))
    _, requests = remote_queue
    requests.clear()
    assert queue.enqueue('retired', {'id': 'job'}, 'never send') == {
        'execution_id': 'retired', 'status': 'delivered',
        'finished_at': '2026-12-01T00:00:00+00:00',
    }
    assert [path for _, path, _ in requests] == ['/exec']
    with queue._transaction() as conn:
        assert run_one(conn, 'SELECT * FROM deliveries WHERE execution_id=?',
                       ('retired',), read_only=True).fetchone() is None


def test_finish_and_retention_are_one_atomic_batch(remote_queue, monkeypatch):
    _, requests = remote_queue
    monkeypatch.setattr(queue, 'MAX_TERMINAL_DELIVERIES', 0)
    queue.enqueue('finish-once', {'id': 'private-job'}, 'private content')
    assert queue.claim_next()['execution_id'] == 'finish-once'
    requests.clear()
    assert queue._finish('finish-once', error=None)
    assert [path for _, path, _ in requests] == ['/exec']
    assert queue.get_status('finish-once')['status'] == 'delivered'
    assert queue.enqueue('finish-once', {'id': 'replacement'}, 'never send')['status'] == 'delivered'
    assert queue.claim_next() is None


def test_failed_retention_rolls_back_completion(remote_queue, monkeypatch):
    queue.enqueue('finish-rollback', {'id': 'job'}, 'content')
    assert queue.claim_next()['execution_id'] == 'finish-rollback'
    monkeypatch.setattr(queue, '_terminal_prune_statements',
                        lambda: [('DELETE FROM missing_retention_table', ())])
    import sqlite3

    with pytest.raises(sqlite3.OperationalError, match='missing_retention_table'):
        queue._finish('finish-rollback', error=None)
    row = queue.get_status('finish-rollback')
    assert row['status'] == 'delivering'
    assert row['content'] == 'content'
    assert row['finished_at'] is None


def test_claim_is_one_atomic_write_batch(remote_queue):
    _, requests = remote_queue
    queue.enqueue('claim-a', {'id': 'a'}, 'hello')
    requests.clear()
    assert queue.claim_next()['execution_id'] == 'claim-a'
    assert [path for _, path, _ in requests] == ['/v1/stores/cron/pending-delivery-keys', '/exec']
    write = requests[-1][2]
    assert write['read_only'] is False
    assert 'RETURNING *' in write['statements'][-1]['sql']
    assert queue.claim_next() is None


def test_idle_claim_never_opens_a_writer(remote_queue):
    _, requests = remote_queue
    assert queue.claim_next() is None
    assert [path for _, path, _ in requests] == ['/v1/stores/cron/pending-delivery-keys']


def test_claim_preserves_instant_order_across_dst(remote_queue, monkeypatch):
    from datetime import datetime

    _, requests = remote_queue
    monkeypatch.setattr(queue, '_hermes_now', lambda: datetime.fromisoformat('2026-11-01T01:50:00-04:00'))
    queue.enqueue('z-earlier', {'id': 'first'}, 'first')
    monkeypatch.setattr(queue, '_hermes_now', lambda: datetime.fromisoformat('2026-11-01T01:10:00-05:00'))
    queue.enqueue('a-later', {'id': 'second'}, 'second')
    requests.clear()
    assert queue.claim_next()['execution_id'] == 'z-earlier'
    assert queue.claim_next()['execution_id'] == 'a-later'
    assert not any('/tx/' in path for _, path, _ in requests)


def test_two_remote_claimers_never_own_the_same_send(remote_queue):
    _, requests = remote_queue
    for index in range(2):
        queue.enqueue(str(index), {'id': str(index)}, 'hello')
    requests.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(lambda _: queue.claim_next(), range(2)))
    assert {item['execution_id'] for item in claimed if item} == {'0', '1'}
    assert not any('/tx/' in path for _, path, _ in requests)


def test_recovery_cannot_enter_between_claim_commit_and_registration(remote_queue, monkeypatch):
    from contextlib import contextmanager

    queue.enqueue('register-race', {'id': 'a'}, 'hello')
    original = queue._transaction
    exits = 0
    recovery = []

    def recover_if_unlocked():
        # Nonblocking acquisition makes the interleaving deterministic without
        # deadlocking a correct claimant that still owns the local lock.
        if not queue._lock.acquire(blocking=False):
            return None
        try:
            return queue.recover_abandoned()
        finally:
            queue._lock.release()

    @contextmanager
    def after_commit():
        nonlocal exits
        with original() as conn:
            yield conn
        exits += 1
        if exits == 2:  # First exit is the idle observation, second is claim commit.
            with ThreadPoolExecutor(max_workers=1) as pool:
                recovery.append(pool.submit(recover_if_unlocked).result(timeout=5))

    monkeypatch.setattr(queue, '_transaction', after_commit)
    claimed = queue.claim_next()
    assert claimed is not None and claimed['execution_id'] == 'register-race'
    assert recovery == [None]
    assert queue.get_status('register-race')['status'] == 'delivering'
    assert 'register-race' in queue._ACTIVE_DELIVERIES


def test_lost_claim_response_does_not_register_or_replay(remote_queue, monkeypatch):
    from cron.storage.connection import Connection
    queue.enqueue('uncertain', {'id': 'a'}, 'hello')
    queue._ACTIVE_DELIVERIES.discard('uncertain')
    original = Connection._post
    def lose_ack(client, path, payload, **kwargs):
        result = original(client, path, payload, **kwargs)
        if path == '/exec':
            raise StoreUnavailable('lost commit acknowledgement')
        return result
    monkeypatch.setattr(Connection, '_post', lose_ack)
    with pytest.raises(StoreUnavailable, match='acknowledgement'):
        queue.claim_next()
    assert 'uncertain' not in queue._ACTIVE_DELIVERIES
    monkeypatch.setattr(Connection, '_post', original)
    assert queue.claim_next() is None
    assert queue.get_status('uncertain')['status'] == 'delivering'
