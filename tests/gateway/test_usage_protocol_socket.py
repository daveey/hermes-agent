"""Staged protocol across actual dispatcher/owner/worker/socket/loopback SDK.

Only the fixture bootstrap enables v2. Native production remains disabled until
seal/ingress/compatibility acceptance. No provider or private-board operations.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env


@pytest.mark.platforms('linux')
def test_real_managed_accounting_socket(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'state'
    env = child_env()
    env.update(HOME=str(tmp_path / 'user'), USERPROFILE=str(tmp_path / 'user'),
               HERMES_HOME=str(home), PYTHONPATH=str(root))
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/usage_protocol_probe.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=180, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((home / 'usage-socket-receipt.json').read_text())
    assert receipt['required_reservations'] == receipt['starts']
    assert receipt['starts'] >= 1
    assert any(value.startswith('main/') for value in receipt['adapters']), receipt
    assert any(value.startswith('auxiliary/') for value in receipt['adapters']), receipt
    assert receipt['requests'] >= 1
    assert receipt['closes'] == receipt['starts']
    assert receipt['usage_final'] is False
    assert receipt['runtime_receipts'] >= receipt['requests']
    assert receipt['partial_pending'] is True
