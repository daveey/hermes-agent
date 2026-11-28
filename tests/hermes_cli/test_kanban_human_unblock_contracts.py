"""Defensive custody seams and CLI dispatch, with real disposable SQLite.

The transport is controlled here; actual HTTP/process composition lives in the
separate *_board files. No local history is manufactured as resolution proof.
"""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as human
from tests.hermes_cli import test_kanban_human_unblock as helpers

kanban_home = helpers.kanban_home


@pytest.fixture
def captured(kanban_home):
    helpers.support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        task = kb.create_task(conn, title='immutable command seam', assignee='default')
        owned = human.freeze(conn, 'board', 'home', task, helpers.snapshot(), ['operator', 'reason'], lambda c: None)
        row = dict(conn.execute('SELECT * FROM kanban_sync_outbox WHERE op_id=?', (owned['op_id'],)).fetchone())
        yield conn, task, owned, row


def test_missing_journal_is_not_custody(kanban_home):
    with kbc.connect_closing() as conn:
        assert human.command(conn, 'absent') is None
        assert human.pending(conn, 'absent') is None
        human.install(conn)
        assert human.command(conn, 'absent') is None
        assert human.pending(conn, 'absent') is None


@pytest.mark.parametrize('field,value', [('op', 'retain'), ('task', 'other'), ('client_op_id', 'other')])
def test_outbox_fields_must_match_immutable_identity(captured, field, value):
    conn, _task, _owned, row = captured
    wire = json.loads(row['fields'])
    wire[field] = value
    with pytest.raises(ValueError, match='outbox mismatch'):
        human.outbound(conn, row | {'fields': wire})


@pytest.mark.parametrize('change', ['missing', 'bytes', 'digest', 'rejected'])
def test_outbound_requires_exact_owned_bytes(captured, monkeypatch, change):
    conn, _task, owned, row = captured
    changed = dict(owned)
    if change == 'bytes':
        changed['request_json'] = '{}'
    elif change == 'digest':
        changed['request_sha256'] = '0' * 64
    elif change == 'rejected':
        changed['delivery_state'] = 'rejected'
    monkeypatch.setattr(human, 'command', lambda *a: None if change == 'missing' else changed)
    with pytest.raises(ValueError, match='lost immutable custody'):
        human.outbound(conn, row)


def test_definitive_refusal_allows_new_explicit_capture_not_pending_remint(captured):
    conn, task, old, row = captured
    result = dict(client_op_id=old['op_id'], status='rejected', reason='revision_conflict')
    with kb.write_txn(conn):
        human.record_result(conn, row, result, final=True)
    snapshot = helpers.snapshot() | {'expected_revision': 3, 'resolution': 'unresolved'}
    current = human.freeze(conn, 'board', 'home', task, snapshot, None, lambda c: None)
    assert current['op_id'] != old['op_id']
    assert json.loads(current['request_json'])['expected_revision'] == 3
    assert human.command(conn, old['op_id'])['result_json'] == human.canonical(result)
    assert human.freeze(conn, 'board', 'home', task, snapshot, None, lambda c: None) == current
    assert conn.execute(f'SELECT COUNT(*) FROM {human.TABLE}').fetchone()[0] == 2


def test_pending_freeze_retains_first_capture_and_guard(captured):
    conn, task, owned, _row = captured
    checked = []
    changed = helpers.snapshot() | {'expected_identity': 'c' * 32 + ':' + 'd' * 32}
    assert human.pending(conn, task) == owned
    assert human.freeze(conn, 'board', 'home', task, changed, None, lambda c: checked.append(c)) == owned
    assert checked == [conn]
    with kb.write_txn(conn):
        conn.execute(f"UPDATE {human.TABLE} SET delivery_state='applied' WHERE op_id=?", (owned['op_id'],))
    assert human.pending(conn, task) is None
    again = human.freeze(conn, 'board', 'home', task, helpers.snapshot(), None, lambda c: None)
    assert again['op_id'] == owned['op_id']


@pytest.mark.parametrize('failure', ['missing', 'foreign'])
def test_result_requires_command_identity(captured, monkeypatch, failure):
    conn, _task, owned, row = captured
    if failure == 'missing':
        monkeypatch.setattr(human, 'command', lambda *a: None)
    with pytest.raises(ValueError, match='result identity mismatch'):
        human.record_result(conn, row, {'client_op_id': 'foreign' if failure == 'foreign' else owned['op_id'], 'status': 'applied'})


@pytest.mark.parametrize('status,reason,final,expected', [
    ('applied', None, False, 'applied'), ('rejected', 'not_owner', False, 'rejected'),
    ('rejected', 'storage_error', False, 'deferred'), ('rejected', 'storage_error', True, 'rejected'),
    ('unknown', None, False, 'deferred')])
def test_result_lifecycle_retains_original_outcome(captured, status, reason, final, expected):
    conn, task, owned, row = captured
    result = dict(client_op_id=owned['op_id'], status=status, reason=reason)
    with kb.write_txn(conn):
        assert human.record_result(conn, row, result, final=final) == expected
    current = human.command(conn, owned['op_id'])
    outbox = conn.execute('SELECT * FROM kanban_sync_outbox WHERE op_id=?', (owned['op_id'],)).fetchone()
    if expected == 'deferred':
        assert current['delivery_state'] == 'unknown' and current['result_json'] is None
        assert outbox['attempts'] == 1 and outbox['retry_after'] is not None
        assert not list(conn.execute('SELECT * FROM task_comments WHERE task_id=?', (task,)))
    else:
        assert current['result_json'] == human.canonical(result)
        with kb.write_txn(conn):
            assert human.record_result(conn, row, dict(result, status='unknown')) == 'deferred'
        assert human.command(conn, owned['op_id']) == current
        if expected == 'applied':
            assert outbox is None
            assert len(list(conn.execute('SELECT * FROM task_comments WHERE task_id=?', (task,)))) == 1
        else:
            assert outbox['state'] == 'rejected' and outbox['last_error'] == reason
            assert not list(conn.execute('SELECT * FROM task_comments WHERE task_id=?', (task,)))


@pytest.mark.parametrize('mode,has_state,kind,pending,typed', [
    ('primary', True, 'needs_input', False, True), ('primary', True, None, True, True),
    ('shadow', True, 'needs_input', False, False), ('primary', False, 'needs_input', False, False),
    ('primary', True, None, False, False), ('primary', True, 'dependency', False, False)])
def test_cli_route_keeps_ordinary_unblock_and_pending_recovery(captured, monkeypatch, mode, has_state, kind, pending, typed):
    from hermes_cli import kanban_cli_release as cli
    from hermes_cli import kanban_terminal_guard as terminal
    conn, task, _owned, _row = captured
    with kb.write_txn(conn):
        conn.execute('UPDATE tasks SET block_kind=? WHERE id=?', (kind, task))
    monkeypatch.setattr(sync, 'board_mode', lambda c: mode)
    monkeypatch.setattr(sync, 'sync_state', lambda c: {'board_id': 'board'} if has_state else None)
    monkeypatch.setattr(human, 'pending', lambda *a: {'pending': True} if pending else None)
    calls = []
    monkeypatch.setattr(cli, 'cli_guard', lambda *a: lambda c: calls.append('guard'))
    monkeypatch.setattr(terminal, 'unblock_held', lambda *a, **kw: False)
    def execute(c, tid, *, reason, guard):
        assert c is conn and tid == task and reason == ['actor', 'reason']
        guard(c)
        calls.append('typed')
    monkeypatch.setattr(human, 'execute', execute)
    monkeypatch.setattr(kb, 'unblock_task', lambda *a, **kw: calls.append('local') or True)
    assert cli._unblock(conn, task, ['actor', 'reason'], SimpleNamespace(), 'actor')
    assert calls == (['guard', 'typed'] if typed else ['local'])


@pytest.mark.parametrize('refusal', [None, 'exact terminal refusal'])
def test_cli_terminal_guard_precedes_send(captured, monkeypatch, refusal, capsys):
    from hermes_cli import kanban_cli_release as cli
    from hermes_cli import kanban_terminal_guard as terminal
    conn, task, _owned, _row = captured
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET block_kind='needs_input' WHERE id=?", (task,))
    monkeypatch.setattr(terminal, 'unblock_held', lambda *a, **kw: True)
    monkeypatch.setattr(kb, 'unblock_refusal', lambda *a: refusal)
    monkeypatch.setattr(cli, 'cli_guard', lambda *a: lambda c: pytest.fail('terminal refusal reached guard'))
    monkeypatch.setattr(human, 'execute', lambda c, tid, **kw: kw['guard'](c))
    monkeypatch.setattr(kb, 'unblock_task', lambda *a, **kw: pytest.fail('typed refusal fell back locally'))
    assert not cli._unblock(conn, task, None, SimpleNamespace(), 'actor')
    assert (refusal or 'terminal release held') in capsys.readouterr().err


@pytest.mark.parametrize('pending,outcome', [(True, 'applied'), (False, 'applied'),
    (True, 'unknown'), (True, 'rejected')])
def test_execute_keeps_frozen_command_and_observes_canonical_pull(captured, monkeypatch, pending, outcome):
    from hermes_cli import kanban_sync_client as client
    conn, task, owned, _row = captured
    if not pending:
        task = kb.create_task(conn, title='fresh canonical capture', assignee='default')
    calls = []
    class Hub:
        ident = SimpleNamespace(gateway='home')
        def __init__(self, identity, *, deadline):
            calls.append('open')
        def decision_retain_capability(self, board):
            calls.append('capability')
            return {'decision_retain': 1, 'human_unblock': 1}
        def human_block_preflight(self, board, tid):
            calls.append('preflight')
            return helpers.snapshot() | {'task': tid}
        def close(self):
            calls.append('close')
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', Hub)
    def push(c, hub, board, gateway, *, primary):
        assert c is conn and board == 'board' and gateway == 'home' and primary
        assert not c.in_transaction
        calls.append('push')
        row = c.execute("SELECT * FROM kanban_sync_outbox WHERE row_uid=? AND op='unblock_human'", (task,)).fetchone()
        if row and outcome != 'unknown':
            with kb.write_txn(c):
                human.record_result(c, dict(row), dict(client_op_id=row['op_id'], status=outcome, reason='not_owner'))
    monkeypatch.setattr(client, 'push', push)
    def pull(c, hub, board, *, observers, partition):
        assert c is conn and observers and partition == 'home'
        calls.append('pull')
    monkeypatch.setattr(client, 'pull', pull)
    guard = lambda c: calls.append('guard')
    if outcome == 'applied':
        assert human.execute(conn, task, guard=guard)['status'] == 'applied'
    else:
        with pytest.raises(ValueError, match='delivery unknown' if outcome == 'unknown' else 'canonical human unblock refused'):
            human.execute(conn, task, guard=guard)
    prefix = ['open'] if pending else ['open', 'capability', 'push', 'pull', 'preflight', 'guard']
    assert calls == prefix + ['guard', 'push'] + (['pull'] if outcome == 'applied' else []) + ['close']
    if pending:
        assert human.command(conn, owned['op_id'])['request_json'] == owned['request_json']


@pytest.mark.parametrize('coordinate', ['board', 'gateway'])
def test_execute_refuses_foreign_frozen_capture_before_send(captured, monkeypatch, coordinate):
    from hermes_cli import kanban_sync_client as client
    conn, task, owned, _row = captured
    monkeypatch.setattr(human, 'pending', lambda *a: owned | {coordinate: 'foreign'})
    closed = []
    monkeypatch.setattr(client, 'load_identity', lambda: object())
    monkeypatch.setattr(client, 'Hub', lambda *a, **kw: SimpleNamespace(ident=SimpleNamespace(gateway='home'), close=lambda: closed.append(True)))
    monkeypatch.setattr(client, 'push', lambda *a, **kw: pytest.fail('foreign command sent'))
    with pytest.raises(ValueError, match='another Board or gateway'):
        human.execute(conn, task, guard=lambda c: pytest.fail('foreign reached guard'))
    assert closed == [True]


@pytest.mark.parametrize('state,mode', [(None, 'primary'), ({'board_id': 'board'}, 'shadow')])
def test_execute_requires_canonical_primary(captured, monkeypatch, state, mode):
    from hermes_cli import kanban_sync_client as client
    conn, task, _owned, _row = captured
    monkeypatch.setattr(sync, 'sync_state', lambda c: state)
    monkeypatch.setattr(sync, 'board_mode', lambda c: mode)
    monkeypatch.setattr(client, 'load_identity', lambda: pytest.fail('local mode loaded transport'))
    with pytest.raises(ValueError, match='canonical primary Board'):
        human.execute(conn, task, guard=lambda c: None)


def test_batch_cuts_only_at_special_operations():
    from hermes_cli import kanban_actionability_transport as act
    ordinary = {'op': 'put'}
    for special in ('retain', act.KIND, human.KIND):
        row = {'op': special}
        assert act.own_batch([row, ordinary]) == [row]
        assert act.own_batch([ordinary, row, ordinary]) == [ordinary]
    assert act.own_batch([ordinary, ordinary]) == [ordinary, ordinary]
