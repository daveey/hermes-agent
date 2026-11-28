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


#: Canonical reads one maintenance pass may spend: count and wall clock (slow successes count too).
PASS_READS = 8
PASS_SECONDS = 10.0
READ_SECONDS = 5.0


class Reader:
    """One pass of canonical residue reads.

    The Board capability is read once. The first transport/auth failure marks the
    pass down, so later cards get 'unavailable' without HTTP: an outage cannot fan
    out. A pass also stops after PASS_READS reads or PASS_SECONDS, slow successes
    included; skipped cards report 'deferred' and are retried next pass. A Board
    that does not advertise human_unblock gives 'unsupported': never resolved.
    """

    def __init__(self, *, reads=PASS_READS, seconds=PASS_SECONDS, clock=time.monotonic):
        self.left, self.clock = reads, clock
        self.until = clock() + seconds
        self.down = False
        self.supported = None
        self.calls = 0

    def _hub(self):
        from hermes_cli import kanban_sync_client as client
        return client.Hub(client.load_identity(), deadline=min(self.clock() + READ_SECONDS, self.until))

    def observe(self, conn, task):
        """No local proof fallback; never perform HTTP under a SQLite transaction."""
        from hermes_cli import kanban_sync_client as client
        from hermes_cli.kanban_human_unblock import preflight, supported
        state = sync.sync_state(conn)
        if conn.in_transaction or not state or sync.board_mode(conn) != 'primary' or self.down:
            return 'unavailable'
        if self.supported is False:
            return 'unsupported'
        if self.left <= 0 or self.clock() >= self.until:
            return 'deferred'
        self.left -= 1
        self.calls += 1
        try:
            hub = self._hub()
            try:
                if self.supported is None:
                    self.supported = supported(hub, state['board_id'])
                    if not self.supported:
                        return 'unsupported'
                return preflight(hub, state['board_id'], task)['resolution']
            finally:
                hub.close()
        except (ValueError, OSError, RuntimeError, client.Resync):
            self.down = True
            return 'unavailable'


def observe(conn, task):
    """One-card read (settlement path); same rules as a Reader pass."""
    return Reader(reads=1, seconds=READ_SECONDS).observe(conn, task)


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
