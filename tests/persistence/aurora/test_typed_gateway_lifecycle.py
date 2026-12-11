"""Public Aurora assembly boots and shuts down without whole-scope receipt cuts."""
from types import SimpleNamespace
from dataclasses import replace
import os
import threading

import pytest

import persistence_assembly
from persistence import ProfileScope
from persistence.aurora._transport import AuroraTransport
from hermes_cli.control_plane import ControlPlaneError
from tests.persistence.aurora.test_typed_subagents import StateCP, write
from persistence.authority.subagents import SubagentState
from tests.persistence.aurora import test_relational_creation_recovery as creation


@pytest.fixture
def candidate():
    return creation.candidate.__wrapped__()


class GatewayCP(StateCP):
    def request(self, method, path, *, body=None, query=None, **kwargs):
        # Even an attempted read is a failure, including one swallowed by a
        # best-effort startup backfill.
        if '/authority/receipt' in path:
            self.calls.append((method, path, body, query))
            raise AssertionError('Whole-scope receipt read rejected')
        if path.startswith('/v1/state/subagents'):
            result = super().request(method, path, body=body, query=query, **kwargs)
            if result is None:
                raise ControlPlaneError('missing', status=404)
            return result
        self.calls.append((method, path, body, query))
        if path == '/v1/runtime/epochs/latest':
            return {'epoch': 2}
        if path == '/v1/runtime/epochs':
            return {'epoch': 2}
        if path == '/v1/runtime/recover':
            return {'recovered': 0, 'recovered_workers': 0}
        if path == '/v1/runtime/admissions':
            return {'admissions': [], 'has_more': False, 'next_after_seq': None}
        if path == '/v1/state/session-receipts' or path == '/v1/state/bindings':
            return {'items': [], 'next_cursor': None}
        if path == '/v1/sessions':
            return {'sessions': [], 'total': 0}
        raise AssertionError((method, path, body, query))


@pytest.mark.asyncio
async def test_public_gateway_startup_shutdown_never_reads_whole_scope_receipts(tmp_path, monkeypatch):
    import persistence.aurora._backend as backend
    from gateway.session_authority import initialize_session_authority
    from gateway.session_cron import unbind_owner
    from agent.subagents import resumable

    (tmp_path / 'install_id').write_text('a' * 32)
    (tmp_path / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', '1')
    cp = GatewayCP()
    monkeypatch.setattr(backend, 'AuroraTransport', lambda: AuroraTransport(cp))
    with persistence_assembly.open_persistence(ProfileScope(tmp_path, 'default')) as store:
        routes = SimpleNamespace(_selected_routing=None, _entries={}, _lock=threading.RLock(),
                                 _ensure_loaded_locked=lambda: None)
        runner = SimpleNamespace(session_store=routes, adapters={}, _draining=False, config={})
        authority = await initialize_session_authority(runner, profile_id='default', instance_id='test', persistence=store)
        try:
            assert authority.epoch == 2
            assert store.coordination.put_subagent(subagent_id='child', write=replace(write(SubagentState.RUNNING), owner_pid=os.getpid()), expected=None)
            monkeypatch.setattr(resumable, '_profile_dbs', lambda: [store.scope])
            assert resumable.note_gateway_shutdown() == 1
            assert store.coordination.get_subagent(subagent_id='child').stop_cause == 'gateway_shutdown'
            assert store.coordination.list_inflight_subagents()[0].subagent_id == 'child'
            assert store.routing.load_routing_entries() == {}
        finally:
            unbind_owner(authority)
    assert not any('/authority/receipt' in path for _, path, _, _ in cp.calls)
    assert any(path == '/v1/state/session-receipts' for _, path, _, _ in cp.calls)

def test_public_binding_materialization_retains_explicit_creation_policy(tmp_path, monkeypatch, candidate):
    import json
    import persistence.aurora._backend as backend

    sid, raw = candidate
    value = json.loads(raw)
    class CreationCP(GatewayCP):
        def request(self, method, path, *, body=None, query=None, **kwargs):
            if path == f'/v1/sessions/{sid}' and method == 'GET':
                self.calls.append((method, path, body, query))
                return {'session': None}
            if path == f'/v1/sessions/{sid}/ensure' and method == 'PUT':
                self.calls.append((method, path, body, query))
                return {'session': {'id': sid}}
            return super().request(method, path, body=body, query=query, **kwargs)

    (tmp_path / 'install_id').write_text('a' * 32)
    (tmp_path / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', '1')
    cp = CreationCP()
    monkeypatch.setattr(backend, 'AuroraTransport', lambda: AuroraTransport(cp))
    with persistence_assembly.open_persistence(ProfileScope(tmp_path, 'default')) as store:
        assert store.bindings._ensure_aurora_session(
            session_id=sid, receipt=value, entry=value['entry'], epoch=2)
    puts = [body for method, path, body, _ in cp.calls
            if method == 'PUT' and path == f'/v1/sessions/{sid}/ensure']
    assert len(puts) == 1
    retained = puts[0]['metadata']['model_config']['_primary_creation_receipt_v1']
    assert json.loads(retained) == value
    assert 'physical_owner' not in puts[0]
    assert not any('/authority/receipt' in path for _, path, _, _ in cp.calls)