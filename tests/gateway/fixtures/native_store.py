"""Native Aurora SessionStore for in-process gateway behavior tests."""
from pathlib import Path
import subprocess
import sys

import pytest

from gateway.config import GatewayConfig
from gateway.session import SessionStore
from tests.gateway.fixtures.local_recovery_probe import child_env
from tests.gateway.fixtures.shell_cp import fixture


@pytest.fixture
def native_store(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[3]
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with fixture().startup_cp(tmp_path) as cp:
        env = child_env() | dict(HERMES_HOME=str(tmp_path), PYTHONPATH=str(root)) | cp.env
        initialized = subprocess.run([
            sys.executable, '-m', 'hermes_cli.direct_cutover', 'initialize',
            '--home', str(tmp_path), '--root-home', str(tmp_path),
            '--evidence', str(tmp_path / 'cutover-evidence'),
        ], cwd=root, env=env, capture_output=True, text=True, timeout=30, check=False)
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        for key, value in cp.env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
        store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
        assert store.persistence is not None
        try:
            yield store, cp
        finally:
            store.close_all_db_handles()
        assert not cp.unhandled, cp.unhandled


