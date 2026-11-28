"""Review t_01a223fbf6e93160 on PR #4795: Board version skew and bounded backlog reads.

(1) Typed human unblock is negotiated from the Board's decision-retain capability.
    An old Board (well-formed capability without human_unblock) keeps the legacy CLI
    unblock, and canonical resolution stays not-resolved. A transport, auth, malformed
    or unknown-version answer fails closed and never downgrades. A frozen typed command
    is never downgraded either.
(2) The dispatcher backlog spends a bounded number of canonical reads per pass
    (count and wall clock, slow successes included), and the first unavailable
    transport stops fan-out to every later card in that pass.
"""
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as unblock
from hermes_cli import kanban_spend_decision as decision
from hermes_cli import kanban_spend_human_resolution as human
from hermes_cli import kanban_spend_reviewer as reviewer
from hermes_cli import kanban_sync_client as client
from tests.hermes_cli import test_kanban_human_resolution_contracts as helpers
from tests.hermes_cli import test_kanban_human_unblock_contracts as contracts
from tests.hermes_cli import test_kanban_human_unblock as unblock_helpers

kanban_home = helpers.kanban_home
stopped = helpers.stopped
captured = contracts.captured

NEW = {'decision_retain': 1, 'frozen_replay': 1, 'human_unblock': 1}
OLD = {'decision_retain': 1, 'frozen_replay': 1}


@pytest.fixture(autouse=True)
def fresh_cursor():
    reviewer._BACKLOG_CURSOR.clear()
    yield
    reviewer._BACKLOG_CURSOR.clear()


def fake_hub(capability, calls):
    def cap(board):
        calls.append('capability')
        if isinstance(capability, BaseException):
            raise capability
        return capability
    return SimpleNamespace(ident=SimpleNamespace(gateway='home'), decision_retain_capability=cap)


# --- (1) capability negotiation -------------------------------------------------

def test_new_board_is_supported_and_old_board_is_positively_unsupported():
    calls = []
    assert unblock.supported(fake_hub(NEW, calls), 'board') is True
    assert unblock.supported(fake_hub(OLD, calls), 'board') is False
    assert calls == ['capability', 'capability']


@pytest.mark.parametrize('answer', [
    client.HubError(401, 'unauthorized'), client.HubError(503, 'rollover'), OSError('offline'),
    client.Resync('floor'), None, [], {}, {'human_unblock': 1},
    OLD | {'human_unblock': 2}, OLD | {'human_unblock': '1'}, OLD | {'human_unblock': True}, OLD | {'human_unblock': None}])
def test_failed_or_unknown_capability_never_reads_as_old_board(answer):
    hub = fake_hub(answer, [])
    with pytest.raises((ValueError, OSError, RuntimeError, client.Resync)):
        unblock.supported(hub, 'board')


def _execute_against(monkeypatch, conn, capability):
    calls = []
    hub = fake_hub(capability, calls)
    hub.close = lambda: calls.append('close')
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', lambda *a, **kw: hub)
    monkeypatch.setattr(client, 'push', lambda *a, **kw: calls.append('push'))
    monkeypatch.setattr(client, 'pull', lambda *a, **kw: calls.append('pull'))
    return calls


def test_execute_on_old_board_raises_unsupported_before_any_write(captured, monkeypatch):
    conn, _task, _owned, _row = captured
    task = kb.create_task(conn, title='old Board fresh unblock', assignee='default')
    calls = _execute_against(monkeypatch, conn, OLD)
    with pytest.raises(unblock.Unsupported):
        unblock.execute(conn, task, guard=lambda c: pytest.fail('old Board reached guard'))
    assert calls == ['capability', 'close']
    assert unblock.pending(conn, task) is None


@pytest.mark.parametrize('failure', [client.HubError(401, 'auth'), OSError('offline'), OLD | {'human_unblock': 9}])
def test_execute_capability_failure_is_a_refusal_not_unsupported(captured, monkeypatch, failure):
    conn, _task, _owned, _row = captured
    task = kb.create_task(conn, title='capability outage', assignee='default')
    calls = _execute_against(monkeypatch, conn, failure)
    with pytest.raises(Exception) as caught:
        unblock.execute(conn, task, guard=lambda c: pytest.fail('outage reached guard'))
    assert not isinstance(caught.value, unblock.Unsupported)
    assert calls == ['capability', 'close']


def test_frozen_typed_command_is_never_renegotiated_or_downgraded(captured, monkeypatch):
    conn, task, owned, _row = captured
    calls = _execute_against(monkeypatch, conn, OLD)
    with pytest.raises(ValueError, match='delivery unknown'):
        unblock.execute(conn, task, guard=lambda c: calls.append('guard'))
    assert 'capability' not in calls and calls[-1] == 'close'
    assert unblock.command(conn, owned['op_id'])['request_json'] == owned['request_json']


def _cli(monkeypatch, conn, task, execute):
    from hermes_cli import kanban_cli_release as cli
    from hermes_cli import kanban_terminal_guard as terminal
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='blocked',block_kind='needs_input' WHERE id=?", (task,))
    calls = []
    monkeypatch.setattr(cli, 'cli_guard', lambda *a: lambda c: calls.append('guard'))
    monkeypatch.setattr(terminal, 'unblock_held', lambda *a, **kw: False)
    monkeypatch.setattr(unblock, 'execute', execute)
    monkeypatch.setattr(kb, 'unblock_task', lambda *a, **kw: calls.append('legacy') or True)
    return cli, calls


def test_cli_on_old_board_keeps_legacy_unblock(captured, monkeypatch):
    conn, _task, _owned, _row = captured
    task = kb.create_task(conn, title='old Board CLI', assignee='default')
    def execute(c, tid, *, reason, guard):
        raise unblock.Unsupported('Board lacks human_unblock1')
    cli, calls = _cli(monkeypatch, conn, task, execute)
    assert cli._unblock(conn, task, ['actor', 'reason'], SimpleNamespace(), 'actor')
    assert calls == ['legacy']


@pytest.mark.parametrize('error', [ValueError('canonical human unblock refused: not_owner'),
                                   OSError('offline'), client.HubError(401, 'auth')])
def test_cli_failed_typed_request_is_never_downgraded(captured, monkeypatch, capsys, error):
    conn, _task, _owned, _row = captured
    task = kb.create_task(conn, title='typed failure', assignee='default')
    def execute(c, tid, *, reason, guard):
        raise error
    cli, calls = _cli(monkeypatch, conn, task, execute)
    assert not cli._unblock(conn, task, None, SimpleNamespace(), 'actor')
    assert calls == []
    assert str(error) in capsys.readouterr().err


def test_old_board_legacy_unblock_leaves_spend_review_held(stopped, monkeypatch):
    """No private mark on an old Board: observation is unsupported and never 'resolved'."""
    conn, _owner, task, _episode = stopped
    reads = []
    hub = fake_hub(OLD, reads)
    hub.human_block_preflight = lambda *a: pytest.fail('old Board preflight attempted')
    hub.close = lambda: None
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', lambda *a, **kw: hub)
    assert human.observe(conn, task) == 'unsupported'
    from hermes_cli import kanban_spend_caused_review as caused
    assert caused.fenced(conn, task, resolved_human=False)


# --- (2) bounded backlog reads --------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def reader_with(monkeypatch, *, capability=NEW, preflight, reads=8, seconds=10.0, clock=None):
    clock = clock or Clock()
    calls = []
    def hub():
        h = fake_hub(capability, calls)
        def read(board, tid):
            calls.append(tid)
            return preflight(tid, clock)
        h.human_block_preflight = read
        h.close = lambda: None
        return h
    reader = human.Reader(reads=reads, seconds=seconds, clock=clock)
    monkeypatch.setattr(reader, '_hub', hub)
    monkeypatch.setattr(unblock, 'preflight', lambda h, board, tid: {'resolution': h.human_block_preflight(board, tid)})
    return reader, calls, clock


def primary(monkeypatch):
    monkeypatch.setattr(sync, 'board_mode', lambda c: 'primary')
    monkeypatch.setattr(sync, 'sync_state', lambda c: {'board_id': 'board'})


def test_first_unavailable_transport_suppresses_fanout(stopped, monkeypatch):
    conn = stopped[0]
    primary(monkeypatch)
    def preflight(tid, clock):
        raise OSError('outage')
    reader, calls, _ = reader_with(monkeypatch, preflight=preflight)
    assert [reader.observe(conn, f't{i}') for i in range(6)] == ['unavailable'] * 6
    assert calls == ['capability', 't0'] and reader.calls == 1


def test_capability_outage_also_suppresses_fanout(stopped, monkeypatch):
    conn = stopped[0]
    primary(monkeypatch)
    reader, calls, _ = reader_with(monkeypatch, capability=OSError('outage'), preflight=lambda *a: 'resolved')
    assert [reader.observe(conn, f't{i}') for i in range(4)] == ['unavailable'] * 4
    assert calls == ['capability']


def test_old_board_reads_capability_once_and_never_preflights(stopped, monkeypatch):
    conn = stopped[0]
    primary(monkeypatch)
    reader, calls, _ = reader_with(monkeypatch, capability=OLD, preflight=lambda *a: pytest.fail('preflight on old Board'))
    assert [reader.observe(conn, f't{i}') for i in range(4)] == ['unsupported'] * 4
    assert calls == ['capability']


def test_read_count_budget_defers_the_rest(stopped, monkeypatch):
    conn = stopped[0]
    primary(monkeypatch)
    reader, calls, _ = reader_with(monkeypatch, preflight=lambda tid, clock: 'resolved', reads=3)
    assert [reader.observe(conn, f't{i}') for i in range(6)] == ['resolved'] * 3 + ['deferred'] * 3
    assert calls == ['capability', 't0', 't1', 't2']


def test_slow_successes_spend_the_wall_clock_budget(stopped, monkeypatch):
    conn = stopped[0]
    primary(monkeypatch)
    def slow(tid, clock):
        clock.t += 4.0
        return 'resolved'
    reader, calls, _ = reader_with(monkeypatch, preflight=slow, reads=100, seconds=10.0)
    assert [reader.observe(conn, f't{i}') for i in range(6)] == ['resolved'] * 3 + ['deferred'] * 3
    assert calls == ['capability', 't0', 't1', 't2']


def test_each_read_deadline_is_capped_by_pass_budget(monkeypatch):
    clock = Clock()
    seen = []
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', lambda ident, *, deadline: seen.append(deadline))
    reader = human.Reader(seconds=2.0, clock=clock)
    reader._hub()
    assert seen == [1002.0]


def _many_stopped(conn, n):
    tasks = []
    for i in range(n):
        task = kb.create_task(conn, title=f'residue {i}', assignee='default')
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='triage',block_kind='needs_input',human_request=NULL WHERE id=?", (task,))
            kb._append_event(conn, task, decision.EVENT, {'cause': 'scope_stopped', 'reason': 'finish original acceptance'})
        episode = reviewer.episode_of(decision.strict_episode(conn, task))
        with kb.write_txn(conn):
            kb._append_event(conn, task, decision.NOTICE, {'episode': episode})
        tasks.append(task)
    return tasks


def _now(conn):
    return conn.execute('SELECT MAX(created_at) FROM task_events').fetchone()[0] + 301


def test_backlog_multi_card_outage_makes_one_read_and_no_diagnostic_storm(stopped, monkeypatch):
    conn = stopped[0]
    tasks = _many_stopped(conn, 6)
    reads = []
    def hub(ident, *, deadline):
        h = fake_hub(NEW, reads)
        def read(board, tid):
            reads.append(tid)
            raise OSError('outage')
        h.human_block_preflight = read
        h.close = lambda: None
        return h
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', hub)
    assert reviewer.queue_backlog(conn, now=_now(conn), cfg=(True, 2)) == []
    assert len([r for r in reads if r != 'capability']) == 1
    assert reads.count('capability') == 1
    held = [t for t in tasks if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_human_unavailable'",
                                              (t,)).fetchone()]
    assert len(held) == len(tasks)  # each stop is told its proof is unavailable; all holds remain
    assert all(kb.get_task(conn, t).status == 'triage' for t in tasks)


def test_backlog_budget_defers_without_diagnostic_and_next_pass_continues(stopped, monkeypatch):
    conn = stopped[0]
    tasks = _many_stopped(conn, 4)
    reads = []
    def hub(ident, *, deadline):
        h = fake_hub(NEW, reads)
        h.human_block_preflight = lambda board, tid: reads.append(tid) or (unblock_helpers.snapshot() | {'task': tid, 'resolution': 'unresolved'})
        h.close = lambda: None
        return h
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', hub)
    monkeypatch.setattr(unblock, 'preflight', lambda h, board, tid: h.human_block_preflight(board, tid))
    now = _now(conn)
    reviewer.queue_backlog(conn, now=now, cfg=(True, 2), reader=human.Reader(reads=2))
    first = [r for r in reads if r != 'capability']
    assert len(first) == 2
    diagnosed = lambda: {t for t in tasks if conn.execute(
        "SELECT 1 FROM task_events WHERE task_id=? AND kind='spend_review_human_unresolved'", (t,)).fetchone()}
    assert diagnosed() == set(first)
    reads.clear()
    reviewer.queue_backlog(conn, now=now, cfg=(True, 2), reader=human.Reader(reads=2))
    assert len([r for r in reads if r != 'capability']) == 2
    assert len(diagnosed()) == 4
