"""Adjacent-valid defensive seams, distinct from reachable canonical HTTP states.

The unresolved-with-applied observation is deliberately supplied to freeze; it
proves the consumer contract, not that Board reuses an incarnation after reblock.
"""
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_spend_caused_review as caused
from tests.hermes_cli import test_kanban_human_unblock_contracts as commands
from tests.hermes_cli import test_kanban_human_resolution_contracts as resolution
from tests.hermes_cli import test_kanban_human_unblock as helpers

kanban_home = helpers.kanban_home
captured = commands.captured
stopped = resolution.stopped


def test_applied_command_is_not_reused_under_unresolved_observation(captured):
    conn, task, old, row = captured
    result = dict(client_op_id=old['op_id'], status='applied')
    with kb.write_txn(conn):
        human.record_result(conn, row, result)
    snapshot = helpers.snapshot() | {'resolution': 'unresolved'}
    current = human.freeze(conn, 'board', 'home', task, snapshot, None, lambda c: None)
    assert current['op_id'] != old['op_id']
    assert human.command(conn, old['op_id'])['result_json'] == human.canonical(result)
    assert human.pending(conn, task) == current


@pytest.mark.parametrize('mode,state', [('shadow', True), ('primary', False), ('primary', True)])
def test_resolved_exemption_requires_primary_and_bound_board(stopped, monkeypatch, mode, state):
    conn, _owner, task, _episode = stopped
    monkeypatch.setattr(sync, 'board_mode', lambda c: mode)
    monkeypatch.setattr(sync, 'sync_state', lambda c: {'board_id': 'board'} if state else None)
    assert bool(caused.fenced(conn, task, resolved_human=True)) == (mode != 'primary' or not state)


@pytest.mark.parametrize('fence', ['frozen', 'missing', 'human-request', 'run'])
def test_positive_resolution_preserves_each_independent_fence(stopped, monkeypatch, fence):
    from hermes_cli import kanban_home_transfer as home
    conn, _owner, task, _episode = stopped
    if fence == 'frozen':
        monkeypatch.setattr(home, 'frozen', lambda c, tid: True)
    elif fence == 'human-request':
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET human_request='independent request' WHERE id=?", (task,))
    elif fence == 'run':
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET current_run_id=123 WHERE id=?', (task,))
    assert caused.fenced(conn, 't_missing' if fence == 'missing' else task, resolved_human=True)


@pytest.mark.parametrize('kind,resolved,expected', [
    ('needs_input', False, True), ('needs_input', True, False),
    (None, False, False), (None, True, False)])
def test_resolution_exemption_does_not_replace_human_kind(stopped, kind, resolved, expected):
    conn, _owner, task, _episode = stopped
    with kb.write_txn(conn):
        conn.execute('UPDATE tasks SET block_kind=? WHERE id=?', (kind, task))
    assert bool(caused.fenced(conn, task, resolved_human=resolved)) == expected


@pytest.mark.parametrize('kind,observation,send', [
    ('needs_input', 'resolved', True), ('needs_input', 'unresolved', False),
    (None, None, True)])
def test_review_observes_only_residue_and_requires_positive_resolution(stopped, monkeypatch, kind, observation, send):
    from hermes_cli import kanban_spend_human_resolution as resolution_reader
    from hermes_cli import kanban_spend_reviewer as reviewer
    conn, _owner, task, episode = stopped
    with kb.write_txn(conn):
        conn.execute('UPDATE tasks SET block_kind=? WHERE id=?', (kind, task))
    observations, sends = [], []
    def observe(c, tid):
        observations.append(tid)
        return observation
    def canonical(c, tid, ep, fields, cap, **kw):
        sends.append((tid, ep, fields, cap))
        raise caused.Refused('controlled transport refusal after admission')
    monkeypatch.setattr(resolution_reader, 'observe', observe)
    monkeypatch.setattr(caused, 'canonical', canonical)
    monkeypatch.setattr(reviewer, 'settings', lambda: (True, 2))
    monkeypatch.setattr(reviewer, 'state', lambda *a: reviewer.STARTED)
    monkeypatch.setattr(reviewer, 'escalate', lambda *a: 'escalated')
    assert caused.review(conn, task, episode, {'decision': 'escalate', 'reason': 'fixture'},
                         {'cause': 'scope_stopped'}) == 'escalated'
    assert observations == ([task] if kind == 'needs_input' else [])
    assert bool(sends) == send


@pytest.mark.parametrize('response', [[], {'invalid': True}])
def test_preflight_wrong_shape_is_typed_unavailable(response):
    hub = SimpleNamespace(ident=SimpleNamespace(gateway='home'),
                          human_block_preflight=lambda *a: response)
    with pytest.raises(ValueError, match='preflight unavailable'):
        human.preflight(hub, 'board', 'task')


def test_preflight_identity_format_is_not_just_its_prefix():
    response = helpers.snapshot() | {'expected_identity': 'a' * 32 + ':not-a-generation'}
    hub = SimpleNamespace(ident=SimpleNamespace(gateway='home'),
                          human_block_preflight=lambda *a: response)
    with pytest.raises(ValueError, match='preflight unavailable'):
        human.preflight(hub, 'board', response['task'])


def test_nonobject_outbox_is_typed_custody_refusal(captured):
    conn, _task, _owned, row = captured
    with pytest.raises(ValueError, match='outbox mismatch'):
        human.outbound(conn, row | {'fields': []})


def test_wire_change_cannot_borrow_an_intact_command_digest(captured):
    conn, _task, _owned, row = captured
    wire = human.frozen_wire(row) | {'expected_revision': 42}
    with pytest.raises(ValueError, match='lost immutable custody'):
        human.outbound(conn, row | {'fields': wire})


def test_applied_result_is_not_transient_even_with_transient_reason(captured):
    conn, _task, owned, row = captured
    result = dict(client_op_id=owned['op_id'], status='applied', reason='storage_error')
    with kb.write_txn(conn):
        assert human.record_result(conn, row, result) == 'applied'
    current = human.command(conn, owned['op_id'])
    assert current['delivery_state'] == 'applied'
    assert current['result_json'] == human.canonical(result)
    assert not conn.execute('SELECT 1 FROM kanban_sync_outbox WHERE op_id=?', (owned['op_id'],)).fetchone()


def test_absent_task_does_not_enter_typed_cli_route(kanban_home, monkeypatch):
    from hermes_cli import kanban_cli_release as cli
    helpers.support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        monkeypatch.setattr(cli, 'cli_guard', lambda *a: lambda c: None)
        monkeypatch.setattr(human, 'execute', lambda *a, **kw: pytest.fail('absent task reached canonical send'))
        local = []
        monkeypatch.setattr(kb, 'unblock_task', lambda *a, **kw: local.append(a[1]) or False)
        assert cli._unblock(conn, 't_missing', None, SimpleNamespace(), 'actor') is False
        assert local == ['t_missing']
