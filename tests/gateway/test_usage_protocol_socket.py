"""Staged protocol across actual dispatcher/owner/worker/socket/loopback SDK.

Only the fixture bootstrap enables v2. Native production remains disabled until
seal/ingress/compatibility acceptance. No provider or private-board operations.
"""
import json
import os
from pathlib import Path
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env
from tests.gateway.fixtures.usage_probe_runner import run_owned_probe


@pytest.mark.platforms('linux')
@pytest.mark.parametrize('mode', ['complete', 'rate_limit', 'billing', 'crash'])
def test_real_managed_accounting_socket(tmp_path, mode):
    root = Path(__file__).resolve().parents[2]
    home = tmp_path / 'state'
    env = child_env()
    env.update(HOME=str(tmp_path / 'user'), USERPROFILE=str(tmp_path / 'user'),
               HERMES_HOME=str(home), PYTHONPATH=str(root), KANBAN_PROBE_MODE=mode)
    result = run_owned_probe([sys.executable, str(root / 'tests/gateway/fixtures/usage_protocol_probe.py')],
                             cwd=root, env=env, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((home / 'usage-socket-receipt.json').read_text())
    assert receipt['required_reservations'] == receipt['starts']
    assert receipt['starts'] >= 1
    assert any(value.startswith('main/') for value in receipt['adapters']), receipt
    if mode == 'complete':
        assert any(value.startswith('auxiliary/') for value in receipt['adapters']), receipt
    assert receipt['requests'] >= 1
    if mode != 'crash':
        assert receipt['closes'] == receipt['starts']
        assert receipt['usage_final'] is False
    assert receipt['runtime_receipts'] >= receipt['requests']
    assert receipt['partial_pending'] is True
    product = json.loads((home / 'receipt.json').read_text())
    if mode in {'rate_limit', 'billing'}:
        assert product['client_exit'] == ['rate_limited', 75]
        assert product['run_outcome'] == 'rate_limited'
    elif mode == 'crash':
        assert product['run_outcome'] == 'crashed'
