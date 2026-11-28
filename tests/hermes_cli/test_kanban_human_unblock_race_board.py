"""Canonical settlement rechecks after an actually positive advisory preflight."""
import sqlite3

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_sync_client as client
from hermes_cli import kanban_spend_reviewer as reviewer
from tests.hermes_cli import test_kanban_human_unblock_holds_board as holds
from tests.hermes_cli import test_kanban_human_unblock_identity_board as identity
from tests.hermes_cli import test_kanban_human_unblock_strict_board as strict

server = strict.server
composed = strict.composed


def test_fresh_hold_between_positive_observation_and_real_settlement(composed, server, monkeypatch, spend_reviewer):
    conn, hub, board, task = composed
    _, noticed = holds.retained(composed)
    path = identity.task_store(server, task)
    monkeypatch.setattr(reviewer, 'review_after_seconds', lambda: 300)
    monkeypatch.setattr(reviewer, 'judge', lambda ctx: dict(decision='release', reason='Finish', remaining_quote=holds.QUOTE))
    original = client.Hub.ops
    calls = []
    def interleave(self, selected_board, operations, **kwargs):
        if any(op.get('op') == 'spend_review' for op in operations):
            assert not calls
            # Explicit raw offline canonical hold fixture. The real CLI's
            # previously positive observation is already captured; canonical
            # transport must recheck current state, not trust that observation.
            server['stop']()
            with sqlite3.connect(path) as db:
                db.execute("UPDATE tasks SET block_kind='needs_input' WHERE uid=?", (task,))
            server['start']()
            verdict = original(self, selected_board, operations, **kwargs)
            calls.append(verdict)
            return verdict
        return original(self, selected_board, operations, **kwargs)
    monkeypatch.setattr(client.Hub, 'ops', interleave)
    assert reviewer.start_due(conn, now=noticed + 300) == [task]
    reviewer.wait_for_reviews()
    assert len(calls) == 1
    assert calls[0]['results'][0]['status'] == 'rejected', calls
    assert 'human' in str(calls[0]['results'][0]).lower(), calls
    client.pull(conn, hub, board, observers=True, partition=hub.ident.gateway)
    snapshot = hub._call('GET', f'/v2/boards/{board}/snapshot')
    canonical = next(row for row in snapshot['tasks'] if row['uid'] == task)
    assert canonical['status'] == 'triage'
    assert canonical['block_kind'] == 'needs_input'
    assert not [row for row in snapshot['task_events'] if row['task_id'] == task and row['kind'] == 'spend_review_granted']
    assert kb.claim_task(conn, task, ttl_seconds=900, claimer='fixture:stale-observer') is None
