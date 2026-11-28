"""SIGKILL crosses both board/runtime reservation commits, not a caught exception."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_state import SessionDB
import hermes_state_runtime as rt
from tests.gateway.fixtures.local_recovery_probe import child_env
from tests.hermes_cli import test_kanban_usage_journal as journal
from tests.waiting import wait_until

running = journal.running


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('point, damage, own', [
    ('board_before_runtime', None, False), ('runtime_before_begin', None, False),
    *[('runtime_before_begin', raw, False) for raw in (
        '{broken', 'null', '[]', '{"policy": null}', '{"policy": []}',
        '{"policy":{"source":"kanban","kanban_json":"{broken"}}',
        '{"policy":{"source":"kanban","kanban_json":"[]"}}',
    )],
    *[('runtime_before_begin', {'stale': kind}, False) for kind in ('missing_run', 'missing_board', 'wrong_claim')],
    ('runtime_before_begin', '{broken', True),
    ('runtime_before_begin', '{"policy":{"source":"kanban","kanban_json":"[]"}}', True),
])
def test_killed_owner_recovery_conserves_required_unknown_and_actual_claim_hold(running, tmp_path, monkeypatch, point, damage, own, caplog):
    board, binding, _ = running
    home = tmp_path / 'owner'
    home.mkdir()
    binding_file = tmp_path / 'binding.json'
    binding_file.write_text(json.dumps(binding))
    root = Path(__file__).resolve().parents[2]
    env = child_env()
    env.update(HERMES_HOME=str(home), HOME=str(tmp_path / 'user'), USERPROFILE=str(tmp_path / 'user'),
               PYTHONPATH=str(root), HERMES_DISABLE_LAZY_INSTALLS='1')
    log = (tmp_path / 'crash.log').open('w')
    process = subprocess.Popen([sys.executable, str(root / 'tests/gateway/fixtures/usage_owner_crash.py'),
                                str(home), str(binding_file), point], cwd=root, env=env,
                               stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
    try:
        assert wait_until(lambda: (home / 'ready.json').exists() or process.poll() is not None, timeout=30)
        assert process.poll() is None, (tmp_path / 'crash.log').read_text()
        scope = json.loads((home / 'ready.json').read_text())
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=10) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)
        log.close()
    with connect_closing(board) as conn:
        before = conn.execute("SELECT uid,payload FROM task_events WHERE kind='usage_worker_reserved'").fetchall()
        assert len(before) == 1
        wire = before[0][1]
        assert json.loads(wire)['required_protocol'] == 2
    # A second real owner store/epoch consumes the original native policy receipt.
    # No live-session injection or worker result is used for accounting recovery.
    db = SessionDB(home / 'state.db')
    try:
        count = db._read_one("SELECT COUNT(*) FROM worker_executions WHERE execution_id=?", (scope['execution_id'],))[0]
        assert count == (0 if point == 'board_before_runtime' else 1)
        epoch = rt.begin_runtime_epoch(db, instance_id='successor')
        rt.recover_session_inputs(db, epoch=epoch)
        from gateway.session_usage_recovery import recover_required_usage
        from hermes_state_local import POLICY_PREFIX
        damage_key = POLICY_PREFIX + 'broken-neighbor'
        if own:
            keys = db._read_all('SELECT key FROM state_meta WHERE key>=? AND key<?',
                                (POLICY_PREFIX, POLICY_PREFIX + '\uffff'))
            assert len(keys) == 1
            damage_key = keys[0][0]
            db._write_sql('DELETE FROM state_meta WHERE key=?', (damage_key,))
        stale_path = home / 'removed-board.db'
        if isinstance(damage, dict):
            # Persist a well-formed orphan BEFORE the healthy policy in key order.
            # No mutation of canonical board history or of the healthy receipt.
            original = db._read_one('SELECT value FROM state_meta WHERE key>=? AND key<?',
                                    (POLICY_PREFIX, POLICY_PREFIX + '\uffff'))[0]
            saved = json.loads(original)
            saved['session_id'] = '000-orphan'
            orphan = json.loads(saved['policy']['kanban_json'])
            if damage['stale'] == 'missing_run':
                orphan['run_id'] += 100000
            elif damage['stale'] == 'missing_board':
                orphan['db'] = str(stale_path)
            else:
                orphan['claim_lock'] += ':stale'
            saved['policy']['kanban_json'] = json.dumps(orphan)
            damage = json.dumps(saved)
            damage_key = POLICY_PREFIX + saved['session_id']
        if damage is not None:
            db._write_sql('INSERT INTO state_meta(key,value) VALUES (?,?)', (damage_key, damage))
        recover_required_usage(db, epoch)
        recover_required_usage(db, epoch)
        assert not stale_path.exists(), 'recovery must not recreate a removed board'
        if damage_key == POLICY_PREFIX + '000-orphan':
            assert 'usage_recovery_binding_pending' in caplog.text
        if damage is not None:
            assert db._read_one('SELECT value FROM state_meta WHERE key=?', (damage_key,))[0] == damage
    finally:
        db.close()
    with connect_closing(board) as conn:
        unknown = conn.execute("SELECT payload FROM task_events WHERE kind='usage_execution_unknown'").fetchall()
        assert len(unknown) == (0 if own else 1)
        if not own:
            assert json.loads(unknown[0][0])['reservation_uid'] == before[0][0]
        assert conn.execute("SELECT payload FROM task_events WHERE kind='usage_worker_reserved'").fetchone()[0] == wire
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind IN ('worker_result','usage_execution_closed','usage_execution_started')").fetchone()
        kb.complete_task(conn, binding['task_id'], summary='fixture lifecycle only')
        conn.execute("UPDATE tasks SET status='ready',current_run_id=NULL WHERE id=?", (binding['task_id'],))
        monkeypatch.setattr('hermes_cli.config.load_config', lambda: {'kanban': {'usage_accounting': {'mode': 'observe'}}})
        assert kb.claim_task(conn, binding['task_id']) is None
        from hermes_cli.kanban_db_sync import pop_claim_deferral
        assert pop_claim_deferral(binding['task_id']) == 'usage_accounting_pending'
        neighbor = kb.create_task(conn, title='healthy independent crash control', assignee='default')
        assert kb.claim_task(conn, neighbor)
