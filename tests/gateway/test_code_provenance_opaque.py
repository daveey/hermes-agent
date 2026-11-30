"""Authenticated immutable opaque snapshots with actual strict consumers."""
import asyncio
from dataclasses import FrozenInstanceError, replace
import hashlib

from types import SimpleNamespace

import pytest

from hermes_cli import code_attestation as ca
from hermes_cli import code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary
from tests.gateway import test_code_provenance_control as helpers
from tests.hermes_cli.test_code_attestation_opaque import Hostile

ledger = helpers.ledger
runtime = helpers.runtime


@pytest.fixture
def opaque_runtime(runtime, monkeypatch):
    a = runtime[2]
    a._opaque_state, a._opaque_bytes, a._opaque_next = 0, 0, 1
    a._opaque_modules, a._opaque_by_name = {}, {}
    a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
    monkeypatch.setattr(a, '_inventory_modules_diagnostic', ca.Attestation._inventory_modules_diagnostic.__get__(a))
    monkeypatch.setattr(a, '_inventory_modules', ca.Attestation._inventory_modules.__get__(a))
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    cut = {}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    return runtime, cut


def test_authenticated_opaque_capture_keeps_strict_consumers_refused(opaque_runtime, monkeypatch):
    from gateway import capsule_contract, quiet_control
    from hermes_cli import git_fingerprint
    runtime, cut = opaque_runtime
    a = runtime[2]
    cut['opaque'] = Hostile()
    monkeypatch.setattr(capsule_contract, 'CORE_ROOT', a.core_root)
    monkeypatch.setattr(git_fingerprint, 'capsule_code_sha', lambda root: a.boot_sha)
    a.route = 'managed-stub'
    quiet = object.__new__(quiet_control.QuietControl)
    quiet._runner = SimpleNamespace(_quiet_code=a)

    async def scenario():
        server, control, params = await helpers.start(runtime)
        try:
            baseline = set(a._unknown)
            response = await helpers.ask(runtime, params)
            assert response['ok'], response
            summary = response['result']
            assert summary['complete'] and not summary['full_provenance']
            assert summary['incomplete'] == ['historical_unretained_provenance', 'opaque_module_provenance']
            page = await helpers.ask(runtime, helpers.page_params(summary, section='metadata'))
            assert page['ok'], page
            rows = page['result']['entries']
            opaque = [r for r in rows if r.get('kind') == 'opaque_module']
            assert opaque == [inv._opaque_row('opaque', 1)]
            census = next(r for r in rows if r.get('kind') == 'module_inventory')
            assert census['opaque_bindings'] == census['retained_opaque_bindings'] == 1
            encoded = b'[' + b','.join(inv.ENCODER.encode(r).encode('ascii') for r in rows) + b']'
            assert hashlib.sha256(encoded).hexdigest() == summary['sections']['metadata']['sha256']
            with pytest.raises(ValueError, match='opaque_module_unattested'):
                a.integrity_observation()
            assert capsule_contract._verified_sha() is None
            assert quiet._code_unknowns(inventory=True)[0] == {'code:unreadable'}
            assert quiet._code_unknowns(inventory=False)[0] == {'code:opaque-module:1'} | {f'code:{r}' for r in baseline}
            assert quiet._code_unknowns(inventory=False)[1]['entries'] == []
            cut.clear()
            assert capsule_contract._verified_sha() is None
            assert set(a.latched_unknowns()) == baseline | {'opaque-module:1'}
            again = await helpers.ask(runtime, params)
            assert again['result']['incomplete'] == summary['incomplete']
            assert control is not None
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_failed_poisoned_b_preserves_a_pages(opaque_runtime, monkeypatch):
    runtime, cut = opaque_runtime
    a = runtime[2]
    async def scenario():
        server, control, params = await helpers.start(runtime)
        try:
            first = await helpers.ask(runtime, params)
            assert first['ok'], first
            summary = first['result']
            assert summary['incomplete'] == ['historical_unretained_provenance']
            before = await helpers.ask(runtime, helpers.page_params(summary, section='metadata'))
            cut['x'] = Hostile()
            def fail(*args):
                raise MemoryError('synthetic allocation fault')
            monkeypatch.setattr(inv, '_validate_append', fail)
            failed = await helpers.ask(runtime, params)
            assert not failed['result']['complete'], failed
            assert a._opaque_state != 0
            cut.clear()
            a._unknown.clear()
            a._blocking_unknowns.clear()
            after = await helpers.ask(runtime, helpers.page_params(summary, section='metadata'))
            assert after['ok'], after
            for key in ('entries', 'sections', 'incomplete', 'captured', 'snapshot_id'):
                assert after['result'][key] == before['result'][key]
            with pytest.raises(ValueError, match='opaque_state_unavailable'):
                a.latched_unknowns()
            with pytest.raises(ValueError, match='opaque_state_unavailable'):
                a.integrity_observation()
            assert len(control._snapshots) == 1
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_pending_b_refusal_preserves_a_and_quiet_unreadability(opaque_runtime):
    from collections import deque
    import threading
    from gateway import quiet_control
    runtime, cut = opaque_runtime
    a = runtime[2]
    a._pending, a._pending_index, a._known = deque(), {}, {}
    a._tls, a._demand = threading.local(), threading.Event()
    a._stopping, a._settler = True, None
    a.defer_comparisons()
    quiet = object.__new__(quiet_control.QuietControl)
    quiet._runner = SimpleNamespace(_quiet_code=a)

    async def scenario():
        server, control, params = await helpers.start(runtime)
        try:
            first = await helpers.ask(runtime, params)
            assert first['ok'] and first['result']['complete'], first
            summary = first['result']
            before = await helpers.ask(runtime, helpers.page_params(summary, section='metadata'))
            code = compile('x = 1', str(a.core_root / 'pending.py'), 'exec')
            a._defer(code, None)
            entry, payload = a._pending[0], a._pending[0][1]
            assert quiet._code_unknowns(inventory=False)[0] == {'code:unreadable'}
            cut['opaque'] = Hostile()
            failed = await helpers.ask(runtime, params)
            assert not failed['result']['complete'], failed
            assert list(a._pending) == [entry] and not entry[2] and entry[1] is payload
            assert a._pending_index[id(code)] is entry
            cut.clear()
            assert quiet._code_unknowns(inventory=True)[0] == {'code:unreadable'}
            assert quiet._code_unknowns(inventory=False)[0] == {'code:unreadable'}
            after = await helpers.ask(runtime, helpers.page_params(summary, section='metadata'))
            assert before['ok'] and after['ok']
            for key in ('entries', 'sections', 'incomplete', 'captured', 'snapshot_id'):
                assert after['result'][key] == before['result'][key]
            assert len(control._snapshots) == 1
        finally:
            await server.stop()
    asyncio.run(scenario())


def test_successful_b_has_new_frozen_result_without_mutating_a(opaque_runtime):
    runtime, cut = opaque_runtime
    async def scenario():
        server, control, params = await helpers.start(runtime)
        try:
            first = await helpers.ask(runtime, params)
            assert first['ok'], first
            a = next(iter(control._snapshots.values()))['snapshot']
            old_rows = a.sections
            cut['x'] = Hostile()
            second = await helpers.ask(runtime, params)
            assert second['ok'], second
            b = next(iter(control._snapshots.values()))['snapshot']
            assert a.inventory.retained_opaque_bindings == 0
            assert b.inventory.retained_opaque_bindings == 1
            assert a.sections is old_rows
            with pytest.raises(FrozenInstanceError):
                a.inventory.opaque_bindings = 8
            with pytest.raises(FrozenInstanceError):
                a.inventory = b.inventory
            old_page = await helpers.ask(runtime, helpers.page_params(first['result']))
            assert not old_page['result']['complete']
            invalid = replace(b, inventory=None)
            with pytest.raises(ValueError, match='module_inventory_unavailable'):
                control._publish('different-peer', {}, invalid, {}, runtime[2])
            assert 'different-peer' not in control._snapshots
        finally:
            await server.stop()
    asyncio.run(scenario())
