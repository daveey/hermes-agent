"""Real resolved-human flow keeps independent local holds and offline recovery.

Judge results are scripted; no provider calls or safety retries occur. Local
post-retain hold injections are labelled backstop fixtures, not Board producers.
"""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_spend_decision as decision
from hermes_cli import kanban_spend_reviewer as reviewer
from tests.hermes_cli import test_kanban_human_unblock_board as base

composed = base.composed
QUOTE = 'Finish the remaining integration and verify the acceptance tests'


def retained(composed):
    from hermes_cli import kanban_retain_transport as transport
    conn, hub, board, task = composed
    assert base.unblock(task) == 0
    assert kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:hold-controls') is not None
    client.push(conn, hub, board, hub.ident.gateway, primary=True)
    run = conn.execute('SELECT uid FROM task_runs WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)',
                       (task,)).fetchone()[0]
    data = dict(version=1, summary=QUOTE, reason='scope_stopped', next_step='Owner decides',
                release_condition='Scoped decision', evidence=['isolated fixture'])
    with kb.write_txn(conn):
        transport.reserve(conn, task, run, data, None)
    client.push(conn, hub, board, hub.ident.gateway, primary=True)
    transport.project(conn, hub, board, transport.confirm(conn, hub, board, run))
    client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
    stop = decision.pending_episode(conn, task)
    assert stop is not None
    decision.safe_ensure_producer(conn, task)
    noticed = reviewer._notice_at(conn, task, stop['uid'])
    assert noticed is not None
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    return stop, noticed


@pytest.mark.parametrize('hold', ['safety', 'human-request', 'quarantine'])
def test_resolved_private_proof_does_not_clear_independent_holds(composed, monkeypatch, spend_reviewer, hold):
    conn, hub, board, task = composed
    stop, noticed = retained(composed)
    assert reviewer.eligible(conn, task, stop['uid'], resolved_human=True)
    with kb.write_txn(conn):
        if hold == 'safety':
            kb._append_event(conn, task, 'decision_hold_restricted',
                             dict(episode=stop['uid'], cause='safety_refusal'))
        elif hold == 'human-request':
            conn.execute("UPDATE tasks SET human_request='fresh independent ask' WHERE id=?", (task,))
        else:
            from hermes_cli import kanban_sync_quarantine as quarantine
            quarantine.install(conn)
            conn.execute('INSERT INTO containment_sync_quarantine_tasks(task_id,receipt_uid,via) '
                         "VALUES (?,?,'direct')", (task, base.uid()))
    # Resolve observation remains genuinely positive; an unrelated failed
    # preflight must not mask these independent refusal predicates.
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'
    assert not reviewer.eligible(conn, task, stop['uid'], resolved_human=True)
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: pytest.fail('independent hold reached judge'))
    monkeypatch.setattr(reviewer, 'review_after_seconds', lambda: 300)
    for offset in (300, 600, 900):
        assert reviewer.start_due(conn, now=noticed + offset) == []
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_started'", (task,)).fetchone()
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_granted'", (task,)).fetchone()
    assert kb.get_task(conn, task).status == 'triage'
    assert kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:held') is None
    assert human.preflight(hub, board, task)['resolution'] == 'resolved'


def test_unavailable_is_not_absence_and_restoration_remains_retryable(composed, monkeypatch, spend_reviewer):
    conn, hub, board, task = composed
    stop, noticed = retained(composed)
    real = client.Hub.human_block_preflight
    monkeypatch.setattr(client.Hub, 'human_block_preflight', lambda *a: (_ for _ in ()).throw(OSError('offline')))
    monkeypatch.setattr(reviewer, 'review_after_seconds', lambda: 300)
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: pytest.fail('offline reached judge'))
    for offset in (300, 600, 900):
        assert reviewer.start_due(conn, now=noticed + offset) == []
    assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='spend_review_human_unavailable'",
                        (task,)).fetchone()[0] == 1
    assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_human_unresolved'", (task,)).fetchone()
    # The ordinary episode producer remains single-owned across repeated
    # diagnostics, rather than manufacturing a second decision owner.
    routes = list(conn.execute("SELECT id FROM tasks WHERE created_by='kanban-spend-budget' AND idempotency_key=?",
                               (f"spend-budget-decision:{task}:{stop['uid']}",)))
    assert len(routes) <= 1
    monkeypatch.setattr(client.Hub, 'human_block_preflight', real)
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: dict(decision='release', reason='Finish integration', remaining_quote=QUOTE))
    assert reviewer.start_due(conn, now=noticed + 901) == [task]
    reviewer.wait_for_reviews()
    client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
    assert kb.get_task(conn, task).status == 'ready'
    assert len(list(conn.execute("SELECT id FROM tasks WHERE created_by='kanban-spend-budget' AND idempotency_key=?",
                                 (f"spend-budget-decision:{task}:{stop['uid']}",)))) == len(routes)
