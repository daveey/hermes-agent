"""Remote claims commit before any send without a retained CP transaction."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from cron import delivery_queue as queue
from persistence.core.errors import StoreUnavailable
from tests.fixtures.cron_primary import remote_queue  # noqa: F401


def test_claim_is_one_atomic_write_batch(remote_queue):
    _, requests = remote_queue
    queue.enqueue('claim-a', {'id': 'a'}, 'hello')
    requests.clear()
    assert queue.claim_next()['execution_id'] == 'claim-a'
    assert [path for _, path, _ in requests] == ['/observe', '/exec']
    write = requests[-1][2]
    assert write['read_only'] is False
    assert 'RETURNING *' in write['statements'][-1]['sql']
    assert queue.claim_next() is None


def test_idle_claim_never_opens_a_writer(remote_queue):
    _, requests = remote_queue
    assert queue.claim_next() is None
    assert [path for _, path, _ in requests] == ['/observe']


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
