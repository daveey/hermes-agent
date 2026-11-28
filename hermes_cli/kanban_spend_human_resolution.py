"""Private canonical residue reads for advisory reviewer selection. [daveey]

Observations never authorize local grants. The Board settlement transaction
rechecks its own private mark and all current independent holds.
"""
from __future__ import annotations

import time

from hermes_cli import kanban_db_sync as sync


def residue(conn, task):
    from hermes_cli.kanban_continuation import HUMAN_BLOCK_KINDS
    row = conn.execute('SELECT human_request,block_kind FROM tasks WHERE id=?', (task,)).fetchone()
    return bool(row and not row[0] and row[1] in HUMAN_BLOCK_KINDS)


def observe(conn, task):
    """No local proof fallback; never perform HTTP under a SQLite transaction."""
    from hermes_cli import kanban_sync_client as client
    from hermes_cli.kanban_human_unblock import preflight
    state = sync.sync_state(conn)
    if conn.in_transaction or not state or sync.board_mode(conn) != 'primary':
        return 'unavailable'
    try:
        hub = client.Hub(client.load_identity(), deadline=time.monotonic() + 5)
        try:
            return preflight(hub, state['board_id'], task)['resolution']
        finally:
            hub.close()
    except (ValueError, OSError, RuntimeError, client.Resync):
        return 'unavailable'


def diagnose(conn, task, episode, observation):
    """One owner diagnostic per exact stop/outcome; unknown remains retryable."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_spend_decision as decision
    from hermes_cli import kanban_spend_reviewer as reviewer
    from hermes_cli.kanban_home_transfer import frozen
    if observation not in ('unresolved', 'unavailable'):
        return
    kind = 'spend_review_human_' + observation
    from hermes_cli import kanban_spend_caused_review as caused
    with kb.write_txn(conn):
        stop = decision.strict_episode(conn, task)
        if (frozen(conn, task) or reviewer.episode_of(stop) != episode or not residue(conn, task)
                or caused.effective_cause(conn, task, stop) not in caused.CAUSES):
            return
        if conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=? AND json_valid(payload) '
                        "AND json_extract(payload,'$.episode')=?", (task, kind, episode)).fetchone():
            return
        reason = ('Canonical private human-resolution proof is absent; historical events are not authority.'
                  if observation == 'unresolved' else
                  'Canonical human-resolution preflight is unavailable; absence has NOT been established.')
        kb._append_event(conn, task, kind, {'episode': episode, 'reason': reason})
        kb.add_comment(conn, task, reviewer.AUTHOR, reason + ' All holds remain. The existing owner must '
                       'resolve or archive this exact stop; automation grants no clearance.', system=True)
    decision.safe_ensure_producer(conn, task)
