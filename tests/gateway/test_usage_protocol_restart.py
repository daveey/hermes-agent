"""Real successor startup, native frozen required policy, physical callbacks."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env
from tests.gateway.fixtures.usage_probe_runner import run_owned_probe


@pytest.mark.platforms('linux')
@pytest.mark.parametrize(('mid_tool', 'mode'), [(False, 'complete'), (True, 'complete'), (False, 'missing_result')],
                         ids=['mid_model', 'mid_tool', 'resumed_rc1_missing_result'])
def test_required_accounting_survives_actual_daemon_successor(tmp_path, mid_tool, mode):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'state'
    env = child_env()
    env.update(HOME=str(tmp_path / 'user'), USERPROFILE=str(tmp_path / 'user'),
               HERMES_HOME=str(home), PYTHONPATH=os.pathsep.join([str(root), str(root / 'tests/gateway/fixtures')]),
               PROBE_MID_TOOL='1' if mid_tool else '0', USAGE_RESTART_MODE=mode)
    result = run_owned_probe([sys.executable, str(root / 'tests/gateway/fixtures/usage_restart_probe.py')],
                             cwd=root, env=env, timeout=420)
    assert result.returncode == 0, result.stdout + result.stderr
    product = json.loads((home / 'receipt.json').read_text())
    assert len(set(product['owner_pids'])) == 2
    assert product['checkpointed'] and product['client_alive_in_gap']
    assert product['clients'] == 1
    if mode == 'complete':
        assert product['client_exit'] == ['clean_exit', 0], product
        assert product['task_status'] == 'done', product
    else:
        fault = json.loads((home / 'missing-result-fault.json').read_text())
        assert fault['exit_code'] == 1
        assert product['task_status'] != 'done', product
    receipt = json.loads((home / 'usage-restart-receipt.json').read_text())
    events = receipt['events']
    reservations = [v for k, v in events if k == 'usage_worker_reserved']
    starts = [v for k, v in events if k == 'usage_execution_started']
    assert len(reservations) == len(starts) == 2, receipt
    assert all(v['required_protocol'] == 2 for v in reservations)
    assert len({v['owner_epoch'] for v in reservations}) == 2
    assert receipt['pending'] is True  # opaque interrupted work is never final-zero
    assert all(receipt['claims'].values()), receipt['claims']
    if mode == 'missing_result':
        assert not any(v.get('pid') == fault['pid'] for k, v in events if k == 'worker_result')
        # The actual result-writer death leaves the exact new execution unclosed.
        rebound = next(v['usage_execution'] for k, v in events if k == 'worker_bound' and v.get('pid') == fault['pid'])
        assert not any(v['execution_id'] == rebound['execution_id'] and v['generation'] == rebound['generation']
                       for k, v in events if k == 'usage_execution_closed')
    request_rows = [(uid, json.loads(raw)) for uid, kind, raw in receipt['wires'] if kind == 'usage_request_started']
    assert {v['execution_id'] for _, v in request_rows} == {v['execution_id'] for v in starts}
    acked = {(execution, json.loads(raw).get('event_uid')) for execution, _, raw in receipt['acks']}
    assert all((v['execution_id'], uid) in acked for uid, v in request_rows)
    assert all(wire in receipt['wires'] for wire in receipt['before']['wires'])
    results = [v for k, v in events if k == 'worker_result']
    assert results and all(v.get('usage_final') is False for v in results)
    assert not any(v.get('usage_no_turn') for v in results)


@pytest.mark.platforms('linux')
def test_probe_timeout_reaps_detached_descendants(tmp_path):
    from tests.e2e.core.dashboard import _reaper
    from tests.waiting import wait_until
    marker = tmp_path / 'detached-pid'
    env = child_env()
    env['HOME'] = str(tmp_path)
    child = "import os,sys,threading; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); threading.Event().wait(120)"
    parent = "import subprocess,sys,threading; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]],start_new_session=True); threading.Event().wait(120)"

    def ready(proc):
        wait_until(lambda: marker.exists() or proc.poll() is not None, timeout=20, what='detached fixture child')
        assert marker.exists()

    with pytest.raises(subprocess.TimeoutExpired):
        run_owned_probe([sys.executable, '-c', parent, child, str(marker)], cwd=tmp_path, env=env, timeout=.1, ready=ready)
    assert _reaper.start_time(int(marker.read_text())) is None
