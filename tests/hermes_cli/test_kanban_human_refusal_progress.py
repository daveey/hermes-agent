"""Task-local Board refusals never latch a residue-read pass; outages still do. [daveey]

Review of PR #4795 @ee6f7b85: one card refused by a healthy Board (404/403/validation)
latched the whole pass and reset the cursor, so it starved every later residue card.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_human_unblock as unblock
from hermes_cli import kanban_spend_human_resolution as human
from hermes_cli import kanban_spend_reviewer as reviewer
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_human_capability_budget as budget
from tests.hermes_cli import test_kanban_human_unblock as unblock_helpers

kanban_home = budget.kanban_home
stopped = budget.stopped
fresh_cursor = budget.fresh_cursor
NEW = budget.NEW


@pytest.mark.parametrize('refusal', [client.HubError(404, 'human_unblock_task_missing'),
                                     client.HubError(403, 'human_unblock_owner_required'),
                                     client.HubError(409, 'conflict'),
                                     ValueError('canonical human-block preflight unavailable or mismatched')])
def test_task_local_refusal_is_that_cards_unavailable_only(stopped, monkeypatch, refusal):
    conn = stopped[0]
    budget.primary(monkeypatch)
    def preflight(tid, clock):
        if tid == 't0':
            raise refusal
        return 'resolved'
    reader, calls, _ = budget.reader_with(monkeypatch, preflight=preflight)
    assert [reader.observe(conn, f't{i}') for i in range(4)] == ['unavailable', 'resolved', 'resolved', 'resolved']
    assert calls == ['capability', 't0', 't1', 't2', 't3']
    assert not reader.down and reader.tripped is None


@pytest.mark.parametrize('failure', [client.HubError(401, 'auth'), client.HubError(429, 'slow down'),
                                     client.HubError(408, 'timeout'), client.HubError(500, 'boom'),
                                     client.HubError(503, 'down'), client.HubError(302, 'moved'),
                                     client.Resync('gone'), OSError('reset'), TimeoutError('slow'),
                                     RuntimeError('unknown')])
def test_board_wide_failure_latches_and_names_the_tripping_card(stopped, monkeypatch, failure):
    conn = stopped[0]
    budget.primary(monkeypatch)
    def preflight(tid, clock):
        raise failure
    reader, calls, _ = budget.reader_with(monkeypatch, preflight=preflight)
    assert [reader.observe(conn, f't{i}') for i in range(4)] == ['unavailable'] * 4
    assert calls == ['capability', 't0'] and reader.down and reader.tripped == 't0'


def test_capability_validation_failure_still_latches(stopped, monkeypatch):
    conn = stopped[0]
    budget.primary(monkeypatch)
    reader, calls, _ = budget.reader_with(monkeypatch, capability={'decision_retain': 1, 'human_unblock': 2},
                                          preflight=lambda *a: pytest.fail('preflight after bad capability'))
    assert [reader.observe(conn, f't{i}') for i in range(3)] == ['unavailable'] * 3
    assert calls == ['capability'] and reader.down


def test_task_local_refusals_still_spend_the_read_budget(stopped, monkeypatch):
    conn = stopped[0]
    budget.primary(monkeypatch)
    def preflight(tid, clock):
        raise client.HubError(404, 'missing')
    reader, calls, _ = budget.reader_with(monkeypatch, preflight=preflight, reads=3)
    assert [reader.observe(conn, f't{i}') for i in range(5)] == ['unavailable'] * 3 + ['deferred'] * 2
    assert calls == ['capability', 't0', 't1', 't2']


def _backlog_hub(monkeypatch, reads, answer):
    def hub(ident, *, deadline):
        h = budget.fake_hub(NEW, reads)
        def read(board, tid):
            reads.append(tid)
            return answer(tid)
        h.human_block_preflight = read
        h.close = lambda: None
        return h
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', hub)
    monkeypatch.setattr(unblock, 'preflight', lambda h, board, tid: h.human_block_preflight(board, tid))


def _diagnosed(conn, tasks, kind):
    return {t for t in tasks if conn.execute(
        'SELECT 1 FROM task_events WHERE task_id=? AND kind=?', (t, kind)).fetchone()}


def _unresolved(tid):
    return unblock_helpers.snapshot() | {'task': tid, 'resolution': 'unresolved'}


def test_persistently_refused_first_card_does_not_starve_healthy_cards(stopped, monkeypatch):
    """Reviewer repro: 4 stops, the sorted-first one 404s on every pass; the rest are read every pass."""
    conn = stopped[0]
    tasks = sorted(budget._many_stopped(conn, 4))
    reads = []
    def answer(tid):
        if tid == tasks[0]:
            raise client.HubError(404, 'human_unblock_task_missing')
        return _unresolved(tid)
    _backlog_hub(monkeypatch, reads, answer)
    now = budget._now(conn)
    per_pass = []
    for _ in range(5):
        reads.clear()
        reviewer.queue_backlog(conn, now=now, cfg=(True, 2), reader=human.Reader())
        per_pass.append(sorted(r for r in reads if r != 'capability'))
    assert per_pass == [tasks] * 5
    assert _diagnosed(conn, tasks, 'spend_review_human_unresolved') == set(tasks[1:])
    assert _diagnosed(conn, tasks, 'spend_review_human_unavailable') == {tasks[0]}
    assert all(kb.get_task(conn, t).status == 'triage' for t in tasks)  # all holds retained


def test_card_tripping_a_board_wide_failure_rotates_to_the_back(stopped, monkeypatch):
    """A card whose read keeps 5xx-ing latches its pass, but later cards are read on the next pass."""
    conn = stopped[0]
    tasks = sorted(budget._many_stopped(conn, 4))
    reads = []
    def answer(tid):
        if tid == tasks[0]:
            raise client.HubError(500, 'boom')
        return _unresolved(tid)
    _backlog_hub(monkeypatch, reads, answer)
    now = budget._now(conn)
    reviewer.queue_backlog(conn, now=now, cfg=(True, 2), reader=human.Reader())
    assert [r for r in reads if r != 'capability'] == [tasks[0]]  # outage latch: no fan-out
    assert reviewer._BACKLOG_CURSOR['after'] == tasks[0]
    reads.clear()
    reviewer.queue_backlog(conn, now=now, cfg=(True, 2), reader=human.Reader())
    assert [r for r in reads if r != 'capability'] == tasks[1:] + [tasks[0]]
    assert _diagnosed(conn, tasks, 'spend_review_human_unresolved') == set(tasks[1:])
    assert all(kb.get_task(conn, t).status == 'triage' for t in tasks)
