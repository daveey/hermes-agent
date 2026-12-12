"""Peer gateway homes boot through Aurora without the retired SQLite child oracle."""
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import daemon
from tests.gateway.test_session_group_peer_daemons import gateways as gateways_fixture
from tests.nix.test_packaged_startup_cp import fixture_module


gateways = gateways_fixture
pytestmark = pytest.mark.live_system_guard_bypass


@pytest.mark.platforms('posix')
def test_peer_gateway_native_aurora_boot(gateways):
    g = gateways()
    with fixture_module().startup_cp(g.target) as cp:
        env = g.target_env | cp.env
        initialized = subprocess.run([
            sys.executable, '-m', 'hermes_cli.direct_cutover', 'initialize',
            '--home', str(g.target), '--root-home', str(g.target),
            '--evidence', str(g.target / 'cutover-evidence'),
        ], cwd=g.root, env=env, capture_output=True, text=True, timeout=30, check=False)
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        with daemon(g.root, g.target, env, barrier=False, entrypoint='gateway.run') as (_, desc):
            assert desc['state'] == 'ready'
            assert not (g.target / 'state.db').exists()
        assert not cp.unhandled
