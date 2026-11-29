"""A board cold open needs the writability guard, not the session/model stack."""
import json
import os
from pathlib import Path
import subprocess
import sys


def test_cold_board_open_does_not_import_session_runtime(tmp_path):
    env = {**os.environ, 'HERMES_HOME': str(tmp_path)}
    done = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), '--cold-probe', str(tmp_path / 'kanban.db')],
        env=env, capture_output=True, text=True, timeout=60, check=True)
    observation = json.loads(done.stdout)
    assert observation['query'] == 1
    assert observation['session_runtime'] == []


def test_writability_preflight_still_runs_before_and_inside_init_lock(tmp_path, monkeypatch):
    import pytest
    from hermes_cli import kanban_db_connect as kbc
    import hermes_state_repair as repair

    path = tmp_path / 'board.db'
    calls = []
    original = repair.preflight_db_writability

    def preflight(target, **kwargs):
        calls.append((target, kwargs))
        original(target, **kwargs)
        if len(calls) == 2:
            raise PermissionError('became read-only while waiting for init lock')

    def no_open(*args, **kwargs):
        raise AssertionError('must not open after preflight refusal')

    monkeypatch.setattr(repair, 'preflight_db_writability', preflight)
    monkeypatch.setattr(kbc, '_open_configured', no_open)
    with pytest.raises(PermissionError, match='became read-only'):
        kbc._connect_cold(path, check_same_thread=True)
    assert calls == [(path, {'db_label': 'kanban.db (board.db)'})] * 2


def _cold_probe(path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from hermes_cli import kanban_db_connect
    with kanban_db_connect.connect_closing(db_path=Path(path)) as conn:
        query = conn.execute('SELECT 1').fetchone()[0]
    print(json.dumps({'query': query, 'session_runtime': [name for name in
          ('hermes_state', 'agent.context_compressor', 'agent.auxiliary_client', 'agent.credential_pool')
          if name in sys.modules]}))


if __name__ == '__main__':
    assert sys.argv[1] == '--cold-probe'
    _cold_probe(sys.argv[2])
