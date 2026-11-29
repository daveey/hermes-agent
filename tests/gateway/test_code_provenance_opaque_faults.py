"""Real poison readers after injected append faults; no allocator-exhaustion claim."""
import asyncio
from types import SimpleNamespace
import time

import pytest

from gateway import capsule_contract, quiet_control
from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
from hermes_cli import git_fingerprint
from tests.gateway import test_code_provenance_control as helpers

ledger = helpers.ledger
runtime = helpers.runtime
pytestmark = pytest.mark.platforms('linux', 'macos')


@pytest.mark.parametrize('boundary', ['blocking_add', 'raw_add', 'row_staging', 'bucket',
    'row_insert', 'index_insert', 'bytes', 'serial', 'generation', 'final_validation'])
@pytest.mark.parametrize('error', [MemoryError, KeyboardInterrupt])
def test_failed_append_remains_unreadable_through_all_consumers(runtime, monkeypatch, boundary, error):
    a = runtime[2]
    # Finish real socket/bootstrap lazy imports before establishing the empty
    # refusal-set control; first bootstrap may record installation identity.
    async def warm_bootstrap():
        server, _control, _params = await helpers.start(runtime)
        await server.stop()
    asyncio.run(warm_bootstrap())
    a.route = 'managed-stub'
    a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
    a._settle = lambda **kwargs: None
    monkeypatch.setattr(a, '_inventory_modules', ca.Attestation._inventory_modules.__get__(a))
    monkeypatch.setattr(a, '_inventory_modules_diagnostic', ca.Attestation._inventory_modules_diagnostic.__get__(a))
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    cut = {}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    monkeypatch.setattr(capsule_contract, 'CORE_ROOT', a.core_root)
    monkeypatch.setattr(git_fingerprint, 'capsule_code_sha', lambda root: a.boot_sha)
    quiet = object.__new__(quiet_control.QuietControl)
    quiet._runner = SimpleNamespace(_quiet_code=a)
    # Otherwise-valid ordinary reader and consumer controls on this fixture.
    assert a.integrity_observation()['unknowns'] == ()
    assert capsule_contract._verified_sha() == a.boot_sha
    assert quiet._code_unknowns(inventory=False)[0] == set()

    fired = []
    def fault():
        fired.append(boundary)
        raise error('injected append fault')
    class FaultSet(set):
        def add(self, value):
            fault()
    class FaultDict(dict):
        def __setitem__(self, key, value):
            fault()
    class Bucket(tuple):
        def __add__(self, other):
            fault()
    class FaultLedger(ca.Attestation):
        def __setattr__(self, name, value):
            if self.__dict__.get('_opaque_state') == 1 and name == self.__dict__.get('_fail_field'):
                fault()
            object.__setattr__(self, name, value)
    a.__class__ = FaultLedger
    raw_mark = a.mark_unknown
    poison_attempts = []
    def mark(reason):
        if reason == 'opaque-state-unavailable':
            poison_attempts.append(reason)
            raise error('poison reporting also fails')
        raw_mark(reason)
    monkeypatch.setattr(a, 'mark_unknown', mark)
    if boundary in ('blocking_add', 'raw_add'):
        setattr(a, '_blocking_unknowns' if boundary == 'blocking_add' else '_unknown', FaultSet())
    elif boundary in ('row_staging', 'bucket', 'row_insert', 'index_insert'):
        original = inv._row_bytes
        def staging(*args):
            assert a._opaque_state == 1
            if boundary == 'row_staging':
                fault()
            size = original(*args)
            if boundary == 'bucket':
                a._opaque_by_name['opaque'] = Bucket()
            else:
                setattr(a, '_opaque_modules' if boundary == 'row_insert' else '_opaque_by_name', FaultDict())
            return size
        monkeypatch.setattr(inv, '_row_bytes', staging)
    elif boundary == 'final_validation':
        monkeypatch.setattr(inv, '_validate_append', lambda *args: fault())
    else:
        a._fail_field = {'bytes': '_opaque_bytes', 'serial': '_opaque_next', 'generation': '_generation'}[boundary]
    value = object()
    cut['opaque'] = value
    with pytest.raises(error):
        inv._retain_opaque(a, 'opaque', value, deadline=None)
    assert fired == [boundary]
    assert poison_attempts == ['opaque-state-unavailable']
    assert a._opaque_state in (1, 2)
    cut.clear()
    # Deliberately remove every alternative refusal: poison must stand alone.
    a._unknown, a._blocking_unknowns = set(), set()
    for reader in (a.latched_unknowns, a.integrity_observation, a.unknowns,
                   a.quiet_unknown_partition,
                   lambda: a.quiet_unknown_partition(inventory=True),
                   lambda: inv.inventory_modules(a),
                   lambda: ordinary.inventory_modules(a),
                   lambda: list(inv.opaque_metadata_rows(a, deadline=None)),
                   lambda: ca.diagnostic_snapshot(deadline=time.monotonic() + 2)):
        with pytest.raises(ValueError, match='opaque_state_unavailable'):
            reader()
    assert quiet._code_unknowns(inventory=False)[0] == {'code:unreadable'}
    assert quiet._code_unknowns(inventory=True)[0] == {'code:unreadable'}
    assert capsule_contract._verified_sha() is None
    async def refused_capture():
        server, control, params = await helpers.start(runtime)
        try:
            response = await helpers.ask(runtime, params)
            assert response['ok'], response
            assert response['result']['complete'] is False
            assert 'snapshot_id' not in response['result']
            assert not control._snapshots
        finally:
            await server.stop()
    asyncio.run(refused_capture())
    assert a._unknown == a._blocking_unknowns == set()
    assert a._opaque_state in (1, 2)
