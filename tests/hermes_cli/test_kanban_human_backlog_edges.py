"""Backlog observation and transaction custody, with real legacy stop fixtures.

Controlled reader/queue seams isolate admission, not canonical settlement authority.
Actual canonical settlement/race proofs live in the composed HTTP files.
"""
import logging

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_spend_decision as decision
from hermes_cli import kanban_spend_human_resolution as human
from hermes_cli import kanban_spend_reviewer as reviewer
from tests.hermes_cli import test_kanban_human_resolution_contracts as helpers

kanban_home = helpers.kanban_home
stopped = helpers.stopped


def notice(conn, task, episode):
    with kb.write_txn(conn):
        kb._append_event(conn, task, decision.NOTICE, {'episode': episode})
    return conn.execute('SELECT MAX(created_at) FROM task_events WHERE task_id=?', (task,)).fetchone()[0] + 301


@pytest.mark.parametrize('observation', ['resolved', 'unresolved', 'unavailable'])
def test_backlog_observation_requires_resolved_and_queues_real_episode(stopped, monkeypatch, observation):
    conn, _owner, task, episode = stopped
    now = notice(conn, task, episode)
    reads = []
    def observe(c, tid):
        assert c is conn and not c.in_transaction
        reads.append(tid)
        return observation
    monkeypatch.setattr(human.Reader, 'observe', lambda self, c, tid: observe(c, tid))
    queued = reviewer.queue_backlog(conn, now=now, cfg=(True, 2))
    assert reads == [task]
    assert queued == ([task] if observation == 'resolved' else [])
    events = list(conn.execute('SELECT payload FROM task_events WHERE task_id=? AND kind=?', (task, reviewer.QUEUED)))
    assert len(events) == (1 if observation == 'resolved' else 0)
    assert kb.get_task(conn, task).status == 'triage'
    if observation == 'resolved':
        assert reviewer.state(conn, task, episode) is not None
    else:
        assert conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=?',
                            (task, 'spend_review_human_' + observation)).fetchone()


@pytest.mark.parametrize('missing', ['episode', 'notice'])
def test_missing_backlog_evidence_is_quiet_refusal_not_caught_type_error(stopped, monkeypatch, caplog, missing):
    conn, _owner, task, episode = stopped
    # The coarse SQL sees an old notice even when the current episode has none.
    now = notice(conn, task, 'old-episode' if missing == 'notice' else episode)
    if missing == 'notice':
        row = conn.execute('SELECT MAX(created_at) FROM task_events WHERE task_id=?', (task,)).fetchone()
        now = row[0] + 301
    monkeypatch.setattr(human.Reader, 'observe', lambda self, *a: pytest.fail('missing evidence reached private HTTP'))
    caplog.set_level(logging.ERROR, logger=reviewer.__name__)
    assert reviewer.queue_backlog(conn, now=now, cfg=(True, 2),
                                  skip={task} if missing == 'episode' else set()) == []
    assert not [r for r in caplog.records if r.exc_info]


@pytest.mark.parametrize('cause', ['scope_stopped', 'safety_refusal'])
def test_optimistic_exemption_only_screens_supported_causes(stopped, monkeypatch, cause):
    conn, _owner, task, episode = stopped
    now = notice(conn, task, episode)
    if cause == 'safety_refusal':
        with kb.write_txn(conn):
            kb._append_event(conn, task, 'decision_hold_restricted', {'episode': episode, 'cause': cause})
    original = reviewer.eligible
    flags, reads = [], []
    def eligible(c, tid, ep, cfg=None, *, resolved_human=False):
        flags.append(resolved_human)
        return original(c, tid, ep, cfg, resolved_human=resolved_human)
    monkeypatch.setattr(reviewer, 'eligible', eligible)
    monkeypatch.setattr(human.Reader, 'observe', lambda self, *a: reads.append(task) or 'resolved')
    assert reviewer.queue_backlog(conn, now=now, cfg=(True, 2)) == ([task] if cause == 'scope_stopped' else [])
    assert reads == ([task] if cause == 'scope_stopped' else [])
    assert flags and all(flags) if cause == 'scope_stopped' else flags == [False]


@pytest.mark.parametrize('changed', [False, True])
def test_current_episode_rechecked_inside_transaction_before_queue(stopped, monkeypatch, changed):
    conn, _owner, task, episode = stopped
    now = notice(conn, task, episode)
    monkeypatch.setattr(human.Reader, 'observe', lambda self, *a: 'resolved')
    current = reviewer._current_episode
    calls = []
    def read(c, tid):
        if c.in_transaction:
            return 'successor-episode' if changed else episode
        return current(c, tid)
    def queue(c, tid, ep, **kwargs):
        assert c.in_transaction
        assert kwargs['resolved_human'] is True
        calls.append((tid, ep))
        return True
    monkeypatch.setattr(reviewer, '_current_episode', read)
    monkeypatch.setattr(reviewer, 'queue', queue)
    assert reviewer.queue_backlog(conn, now=now, cfg=(True, 2)) == ([] if changed else [task])
    assert calls == ([] if changed else [(task, episode)])
