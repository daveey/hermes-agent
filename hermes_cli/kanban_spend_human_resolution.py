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

    The Board capability is read once. The first Board-wide failure (transport,
    resync, 401/429/5xx, a failed capability read) marks the pass down, so later
    cards get 'unavailable' without HTTP: an outage cannot fan out. A task-local
    refusal from a healthy Board (other 4xx, a preflight body that fails
    validation) is that card's 'unavailable' only and does not latch, so one
    persistently refused card cannot starve the cards behind it. A pass also stops
    after PASS_READS reads or PASS_SECONDS, slow successes and refusals included;
    skipped cards report 'deferred' and are retried next pass. A Board that does
    not advertise human_unblock gives 'unsupported': never resolved. ``tripped``
    names the card whose read latched the pass, so the caller can rotate past it.
    """

    def __init__(self, *, reads=PASS_READS, seconds=PASS_SECONDS, clock=time.monotonic):
        self.left, self.clock = reads, clock
        self.until = clock() + seconds
        self.down = False
        self.tripped = None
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
        stage = 'capability'
        try:
            hub = self._hub()
            try:
                if self.supported is None:
                    self.supported = supported(hub, state['board_id'])
                    if not self.supported:
                        return 'unsupported'
                stage = 'preflight'
                return preflight(hub, state['board_id'], task)['resolution']
            finally:
                hub.close()
        except (ValueError, OSError, RuntimeError, client.Resync) as exc:
            if stage == 'preflight' and task_local(exc):
                return 'unavailable'
            self.down, self.tripped = True, task
            return 'unavailable'


def task_local(exc):
    """A refusal about this one card from a Board that answered; anything else is Board-wide.

    Validation of one card's preflight body and HTTP 4xx other than 401/408/429 are
    task-local. Transport, resync, redirects, 401/408/429, 5xx and unknown runtime
    errors latch the pass (fail closed: the card stays held either way).
    """
    from hermes_cli import kanban_sync_client as client
    if isinstance(exc, client.HubError):
        return 400 <= exc.status < 500 and exc.status not in (401, 408, 429)
    return isinstance(exc, ValueError)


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
