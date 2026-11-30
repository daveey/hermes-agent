"""Committed final-dashboard probe; never constructs a ledger or installs an audit hook."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from hermes_cli import code_attestation as ca

ledger = ca._ledger()
report = ledger.route_report()
assert report['route'] == 'managed-stub', report
assert 'bootstrap-provenance-pending' not in ledger._unknown, ledger._unknown
assert any(s['kind'] == 'trusted_launcher_script' for s in ledger.trusted_bootstrap_seed())
root = Path(__file__).resolve().parent
sentinel = root / 'inventory_sentinel.py'
generation = ledger._generation
exec(compile(sentinel.read_bytes(), str(sentinel), 'exec'), {})
assert ledger._generation > generation
assert any(u.get('filename') == str(sentinel) and u.get('source_sha256') == hashlib.sha256(sentinel.read_bytes()).hexdigest() for u in ledger._units)
mode = os.environ['INVENTORY_PROBE_MODE']
if mode == 'defer_cold':
    from hermes_cli import code_inventory_diagnostics as ordinary
    name = 'hermes_cli.code_attestation_inventory'
    assert name not in sys.modules and ordinary._inventory_helper is None
    lock_states = []
    filename = str(root / 'hermes_cli/code_attestation_inventory.py')
    def observe_import(event, args):
        if event == 'exec' and args[0].co_filename == filename:
            lock_states.append((ledger._lock._is_owned(), ledger._deferring))
    sys.addaudithook(observe_import)
    ledger.defer_comparisons()
    assert lock_states == [(False, False)], lock_states
    assert ordinary._inventory_helper is sys.modules[name] and ledger._deferring
    digest = hashlib.sha256(Path(filename).read_bytes()).hexdigest()
    receipts = [u for u in ledger._units if u.get('filename') == filename]
    assert receipts and all(u['source_sha256'] == digest for u in receipts)
    assert not any(s.get('module') == name for s in ledger.trusted_bootstrap_seed())
    assert 'bootstrap-provenance-pending' not in ledger._unknown
    with open(os.environ['ATTEST_PROBE_OUT'], 'w') as stream:
        json.dump({'mode': mode, 'route': report, 'lock_states': lock_states,
                   'receipts': len(receipts), 'fixture_head': ledger.boot_sha}, stream)
    raise SystemExit(0)
if mode in ('socket', 'cold', 'cold_timeout'):
    receipt = {'route': report, 'fixture_head': ledger.boot_sha,
               'sentinel_generation': generation, 'interpreter': sys.executable}
    if mode == 'socket':
        from inventory_socket_probe import run
        result = run(ledger, root, sentinel, receipt)
    else:
        from inventory_cold_probe import run
        result = run(ledger, root, receipt, delayed=mode == 'cold_timeout')
    with open(os.environ['ATTEST_PROBE_OUT'], 'w') as stream:
        json.dump(result, stream)
    raise SystemExit(0)
inventory = importlib.import_module('hermes_cli.code_attestation_inventory')
module = ModuleType('ordinary')
module.__file__ = str(root / 'hermes_cli/code_attestation_snapshot.py')
modules = (('ordinary', module), ('placeholder', None))
inventory.sys = SimpleNamespace(modules=dict(modules))
retained = ledger._modules
before = ledger._generation
with ledger._lock:
    ledger._inventory_modules_diagnostic()
    assert ledger._modules is retained
    assert retained[('ordinary', id(module))][0] is module
    assert retained[('ordinary', id(module))][1] == module.__file__
    assert retained[('placeholder', id(None))] == (None, None)
    assert ledger._generation == before + 2
    ledger._inventory_modules_diagnostic()
    assert ledger._generation == before + 2
result = {'mode': mode, 'route': report, 'sentinel_generation': generation,
          'fixture_head': ledger.boot_sha, 'interpreter': sys.executable,
          'generation': ledger._generation, 'modules': len(retained)}
with open(os.environ['ATTEST_PROBE_OUT'], 'w') as stream:
    json.dump(result, stream)
