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
