"""Exercise the observer under the real managed-stub audit hook, in a disposable repo."""
import sys
from pathlib import Path

import pytest

from tests.hermes_cli import test_code_attestation_route as routes


PROBE = '''import json, os, threading
from hermes_cli import code_attestation as ca, runtime_evidence as evidence, startup_observations
from hermes_cli import config_backend, selection_observations
ledger = ca._installed
# The genuine consumer records its actual frame under the installed audit hook.
# Skip deployment acquisition only inside this disposable fixture process.
config_backend._ensure_bootstrap_env = lambda: None
assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
selected_before_loss = selection_observations.snapshot()
# Fail an actual observer writer before the retained read. This remains a
# disposable managed-stub process, not a serving production generation.
def broken_record(*args):
    raise MemoryError('DO_NOT_DISCLOSE_OBSERVER_FAILURE')
startup_observations._registry._record = broken_record
selection_observations._registry._record = broken_record
assert config_backend.get_config_backend() is config_backend._FILE_BACKEND
assert startup_observations.evaluate('links', {}) == (True, True)
# This import itself is audited and retained before its body executes.
before = (ledger._generation, len(ledger._unknown), len(ledger._pending))
def forbidden(*args, **kwargs):
    raise AssertionError('observer attempted settlement or inventory')
ledger._settle = forbidden
ledger._inventory_modules = forbidden
ledger._inventory_modules_diagnostic = forbidden
first = evidence.runtime_evidence()
after = (ledger._generation, len(ledger._unknown), len(ledger._pending))
held, release = threading.Event(), threading.Event()
def hold():
    with ledger._lock:
        held.set()
        assert release.wait(10)
thread = threading.Thread(target=hold)
thread.start()
assert held.wait(10)
try:
    busy = evidence.ledger_metadata()
finally:
    release.set()
    thread.join(10)
# Only fixture metadata is enlarged, not the install or any shared ledger.
ledger._units.extend([{'filename': '/private/secret', 'source_sha256': 'a' * 64,
                       'token': 'DO_NOT_DISCLOSE'}] * (evidence.MAX_ROWS + 1))
large = evidence.ledger_metadata()
json.dump({'first': first, 'selected_before_loss': selected_before_loss,
           'unchanged': before == after, 'busy': busy,
           'large': large, 'joined': not thread.is_alive()},
          open(os.environ['ATTEST_PROBE_OUT'], 'w'))
'''


@pytest.fixture(scope='module')
def evidence_core(tmp_path_factory):
    root = routes.core.__wrapped__(tmp_path_factory)
    (root / 'attest_probe.py').write_text(PROBE)
    routes._git(root, 'add', '-A')
    routes._git(root, 'commit', '-qm', 'runtime evidence probe')
    return root


@pytest.mark.live_system_guard_bypass
def test_observation_under_real_supported_audit_hook(evidence_core, tmp_path):
    import json
    from hermes_cli import runtime_evidence as evidence
    result = routes.run_stub(tmp_path, Path(sys.executable), routes.current_script(evidence_core))
    assert result['unchanged'] and result['joined']
    assert result['first']['startup']['state'] == 'invalid'
    assert result['first']['startup']['reason'] == 'event_loss'
    assert result['first']['startup']['loaded_closure'] == 'unobserved'
    selected = result['selected_before_loss']
    assert selected['state'] == 'observed'
    backend = next(row for row in selected['sites'] if row['site'] == 'config_backend')
    assert backend['outcomes']['file_selected'] > 0
    assert len(backend['caller_code_sha256']) == 64
    assert result['first']['selection']['reason'] == 'event_loss'
    assert result['first']['selection']['pid'] == result['first']['process']['pid']
    assert result['first']['selection']['source_bytes_coverage'] == 'unobserved'
    first = result['first']['ledger']
    assert first['boot']['route'] == 'managed-stub'
    assert first['boot']['boot_sha'] == routes._git(evidence_core, 'rev-parse', 'HEAD').strip()
    assert len(first['interpreter']['binary_sha256']) == 64
    assert first['executed_units']['included'] > 0
    assert first['bootstrap_seeds']['included'] > 0
    assert result['busy']['reason'] == 'ledger_busy'
    assert result['large']['executed_units']['included'] == evidence.MAX_ROWS
    assert result['large']['executed_units']['truncated']
    assert not first['full_provenance'] and not first['comparisons_settled']
    text = json.dumps(result)
    assert '/private/secret' not in text and 'DO_NOT_DISCLOSE' not in text
    assert str(evidence_core) not in text
