"""Immutable Core human-unblock journal and conservative preflight validation."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_sync as sync
from hermes_cli import kanban_human_unblock as human
from hermes_cli import kanban_spend_human_resolution as resolution
from tests.hermes_cli import kanban_sync_support as support

@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    return support.kanban_home(tmp_path, monkeypatch)


def snapshot():
    return dict(protocol='human_unblock1', task='t_subject', home='home', expected_revision=2,
                expected_identity='a' * 32 + ':' + 'b' * 32, operation_prefix='human1:' + 'a' * 32 + ':',
                resolution='resolved')


@pytest.mark.parametrize('change', [dict(protocol='old'), dict(task='other'), dict(home='foreign'),
                                   dict(expected_revision=True), dict(expected_revision=0),
                                   dict(expected_identity=None), dict(expected_identity='x:y'),
                                   dict(operation_prefix='other'), dict(resolution='unavailable')])
def test_preflight_refuses_malformed_adjacent_valid(change):
    value = snapshot() | change
    hub = SimpleNamespace(ident=SimpleNamespace(gateway='home'), human_block_preflight=lambda *a: value)
    with pytest.raises(ValueError, match='unavailable or mismatched'):
        human.preflight(hub, 'board', 't_subject')


def test_preflight_valid_outcomes():
    for outcome in ('resolved', 'unresolved'):
        value = snapshot() | {'resolution': outcome}
        hub = SimpleNamespace(ident=SimpleNamespace(gateway='home'), human_block_preflight=lambda *a: value)
        assert human.preflight(hub, 'board', 't_subject')['resolution'] == outcome


def test_journal_immutable_identity_replace_and_result(kanban_home):
    support.write_routed_sync_config(kanban_home, True)
    with kbc.connect_closing() as conn:
        sync.set_identity(conn, 'board', 'home')
        sync.set_mode(conn, 'primary')
        task = kb.create_task(conn, title='held journal fixture', assignee='default')
        snap = snapshot() | {'task': task}
        captured = human.freeze(conn, 'board', 'home', task, snap, None, lambda c: None)
        again = human.freeze(conn, 'board', 'home', task, snap, None, lambda c: None)
        assert captured == again
        for statement, args in [
                (f"UPDATE {human.TABLE} SET request_json='{{}}' WHERE op_id=?", (captured['op_id'],)),
                (f'DELETE FROM {human.TABLE} WHERE op_id=?', (captured['op_id'],)),
                (f'INSERT OR REPLACE INTO {human.TABLE} SELECT * FROM {human.TABLE}', ())]:
            with pytest.raises(sqlite3.IntegrityError, match='immutable human unblock'):
                with kb.write_txn(conn):
                    conn.execute(statement, args)
        wire = conn.execute('SELECT * FROM kanban_sync_outbox WHERE op_id=?', (captured['op_id'],)).fetchone()
        assert human.outbound(conn, dict(wire)) == json.loads(captured['request_json'])
        with kb.write_txn(conn):
            result = {'client_op_id': captured['op_id'], 'status': 'applied', 'version': 3}
            assert human.record_result(conn, dict(wire), result) == 'applied'
        with pytest.raises(sqlite3.IntegrityError, match='immutable human unblock result'):
            with kb.write_txn(conn):
                conn.execute(f'UPDATE {human.TABLE} SET result_json=NULL WHERE op_id=?', (captured['op_id'],))
        assert human.command(conn, captured['op_id'])['result_json'] == human.canonical(result)
        assert human.pending(conn, task) is None


def test_unsynced_and_inside_writer_never_probe(kanban_home, monkeypatch):
    from hermes_cli import kanban_sync_client as client
    monkeypatch.setattr(client, 'Hub', lambda *a, **kw: pytest.fail('HTTP under writer or local board'))
    with kbc.connect_closing() as conn:
        assert resolution.observe(conn, 't_absent') == 'unavailable'
        with kb.write_txn(conn):
            assert resolution.observe(conn, 't_absent') == 'unavailable'
            with pytest.raises(ValueError, match='outermost command'):
                human.freeze(conn, 'board', 'home', 't_absent', snapshot(), None, lambda c: None)
