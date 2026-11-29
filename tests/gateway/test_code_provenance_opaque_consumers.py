"""Opaque captures do not grant real quiet admission or capsule prelaunch."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from gateway import capsule_contract, session_kanban_capsule, session_kanban_scope
from hermes_cli import code_attestation as ca, code_attestation_inventory as inv
from hermes_cli import code_inventory_diagnostics as ordinary, git_fingerprint
from hermes_state_runtime import RuntimeStoreError
from tests.gateway import test_quiet_control as quiet_helpers
from tests.gateway import test_code_provenance_control as transport
from tests.hermes_cli import test_code_attestation_snapshot as snapshot_helpers

env = quiet_helpers.env
ledger = snapshot_helpers.ledger
pytestmark = pytest.mark.platforms('linux', 'macos')


@pytest.mark.parametrize('poison', [False, True], ids=['retained', 'poisoned'])
def test_authenticated_quiet_and_capsule_prelaunch_refuse_after_capture(env, ledger, monkeypatch, poison):
    a = ledger
    a.route = 'managed-stub'
    a._unknown, a._blocking_unknowns, a._extension_unknowns = set(), set(), set()
    a._settle = lambda **kw: None
    monkeypatch.setattr(a, '_inventory_modules', ca.Attestation._inventory_modules.__get__(a))
    monkeypatch.setattr(a, '_inventory_modules_diagnostic', ca.Attestation._inventory_modules_diagnostic.__get__(a))
    monkeypatch.setattr(ca, '_installed', a)
    env.runner._quiet_code = a
    monkeypatch.setattr(ordinary, '_inventory_helper', inv)
    cut = {}
    monkeypatch.setattr(inv, 'sys', SimpleNamespace(modules=cut))
    monkeypatch.setattr(capsule_contract, 'CORE_ROOT', a.core_root)
    monkeypatch.setattr(git_fingerprint, 'capsule_code_sha', lambda root: a.boot_sha)
    quiet_helpers.attest(env)
    assert capsule_contract.owner_launch_sha(True) == a.boot_sha
    calls = []
    # Transport-required policy lookup is controlled; provenance and the actual
    # placing_spawn prelaunch ordering are not replaced. No worker is launched.
    monkeypatch.setattr(session_kanban_capsule, 'check_capsule_transport', lambda policy: True)
    monkeypatch.setattr(session_kanban_capsule, 'attach_capsule_transport', lambda policy: calls.append('consume'))
    monkeypatch.setattr(session_kanban_scope, 'resolve_run_scope', lambda policy: calls.append('scope'))

    async def scenario():
        await env.server.start()
        try:
            async def ask(verb, params):
                return await asyncio.to_thread(transport.request, env.root, params, verb)
            before = await ask('quiet-observe-check', {'schema': 1})
            assert before['ok'] and before['result']['admitted'], before
            cut['opaque'] = object()
            captured = ca.diagnostic_snapshot(deadline=time.monotonic() + 2)
            assert captured.inventory.retained_opaque_bindings == 1
            assert b'"opaque-module:1"' in captured.sections['unknowns']
            cut.clear()
            if poison:
                # Fault-matrix tests exercise failed writes. This branch isolates
                # absence of raw reasons so composed consumers must honor state.
                a._opaque_state = 1
                a._unknown, a._blocking_unknowns = set(), set()
            checked = await ask('quiet-observe-check', {'schema': 1})
            assert checked['ok'] and not checked['result']['admitted'], checked
            assert 'unknown:code:unreadable' in checked['result']['reasons']
            assert checked['result']['unattested_code']['entries'] == []
            started = await ask('quiet-observe-start', quiet_helpers.start_params(env))
            assert started['ok'] and not started['result']['valid'], started
            assert 'unknown:code:unreadable' in started['result']['reasons']
            assert 'observer_token' not in started['result']
            assert env.control._episode is None
            with pytest.raises(RuntimeStoreError, match='^capsule_owner_code_unverified$'):
                session_kanban_scope.placing_spawn(lambda *args, **kw: calls.append('spawn'), None)(['worker'])
            assert calls == []
        finally:
            await env.server.stop()
    asyncio.run(scenario())
