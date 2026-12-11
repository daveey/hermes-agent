"""Occurrence dedup reads must not retain HTTP transactions or take writer locks."""
import pytest

from cron import executions, occurrences
from persistence.core.errors import StoreUnavailable
from tests.fixtures import cron_primary

remote_queue = cron_primary.remote_queue
SLOT = '2026-01-05T00:00:00+00:00'


@pytest.mark.parametrize('status,expected', [
    ('completed', True), ('running', False), ('failed', False),
])
def test_completed_occurrence_uses_one_read_only_request(remote_queue, status, expected):
    _, requests = remote_queue
    with executions._transaction() as conn:
        executions._run_one(conn,
            'INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,'
            'finished_at,scheduled_instant) VALUES (?,?,?,?,?,?,?,?,?)',
            ('attempt', 'job', 'builtin', 'owner', -1, status, SLOT, SLOT, SLOT))
    requests.clear()
    assert occurrences.completed_occurrence({'id': 'job'}, SLOT) is expected
    assert [path for _, path, _ in requests] == ['/exec']
    assert all(payload['read_only'] for _, _, payload in requests)


@pytest.mark.parametrize('status,expected', [
    ('completed', True), ('running', True), ('claimed', True), ('failed', False),
])
def test_redelivery_checks_stateless_snapshots(remote_queue, status, expected):
    _, requests = remote_queue
    with executions._transaction() as conn:
        executions._run_one(conn,
            'INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,'
            'finished_at,scheduled_instant) VALUES (?,?,?,?,?,?,?,?,?)',
            ('attempt', 'job', 'builtin', 'owner', -1, status, SLOT, SLOT, SLOT))
    requests.clear()
    assert occurrences.redelivered_occurrence_taken({'id': 'job'}, SLOT, 'later') is expected
    assert [path for _, path, _ in requests] == ['/exec'] * (1 if status in {'running', 'claimed'} else 2)
    assert all(payload['read_only'] for _, _, payload in requests)


def test_unavailable_redelivery_raises_but_completion_remains_best_effort(remote_queue, monkeypatch):
    def unavailable(*args, **kwargs):
        raise StoreUnavailable('offline')

    monkeypatch.setattr('cron.storage.connection.Connection._post', unavailable)
    assert not occurrences.completed_occurrence({'id': 'job'}, SLOT)
    with pytest.raises(StoreUnavailable, match='offline'):
        occurrences.redelivered_occurrence_taken({'id': 'job'}, SLOT, 'later')
