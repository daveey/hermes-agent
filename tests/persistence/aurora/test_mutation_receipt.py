"""Aurora model preparation receives the decoded relational binding policy."""
from dataclasses import asdict
from types import SimpleNamespace
import json

import pytest

from gateway.session_mutation_model import prepare_model
from gateway.session_policy import build_policy
from persistence import ProfileScope
from persistence.authority.runtime import LocalSnapshot, parse_mutation
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora.coordination_cp.relational_receipts import RelationalReceipts
from persistence.aurora.coordination_cp.transaction import Owner
from tests.persistence.aurora.test_typed_session_configs import CP


@pytest.mark.asyncio
@pytest.mark.parametrize('physical', [False, True])
async def test_model_prepare_restores_relational_receipt(tmp_path, monkeypatch, physical):
    cp = CP()
    owner = Owner('a' * 32, str(tmp_path))
    ctx = Context(cp, ProfileScope(tmp_path, 'default'), False,
                  **({'coordination_owner': owner} if physical else {'runtime_scope': owner}))
    runtime = AuroraRuntime(ctx)
    monkeypatch.setattr(runtime, 'current_epoch', lambda: 7)
    monkeypatch.setattr(AuroraSessions, 'get', lambda self, sid: SimpleNamespace(
        runtime_revision=4, runtime_generation=2))
    policy = build_policy({'cwd': str(tmp_path), 'model': 'old'},
                          {'model': {'default': 'old', 'provider': 'openrouter'}})
    receipt = {'session_id': 'sid', 'policy': asdict(policy), 'entry': {'session_id': 'sid'}}
    RelationalReceipts(cp, owner).publish('sid', json.dumps(receipt))
    assert isinstance(json.loads(cp.receipts['sid'])['policy']['config_json'], dict)
    cp.calls.clear()

    snapshot = runtime.prepare_mutation(7, principal_id='user', session_id='sid', request_id='pick',
        expected_revision=4, expected_generation=2, command=parse_mutation('model', {'model': 'reset'}))
    assert isinstance(snapshot, LocalSnapshot)
    # Use the actual gateway consumer, not a replacement that ignores the receipt.
    monkeypatch.setattr('gateway.session_mutation_model._current_route',
                        lambda authority, live, old: ({}, SimpleNamespace(model=old.model, provider='openrouter')))
    monkeypatch.setattr('gateway.session_mutation_model.configured_default', lambda authority: ('old', 'openrouter'))
    prepared = {'snapshot': {'receipt': snapshot.receipt, 'target': snapshot.target,
                             'target_revision': snapshot.target_revision}}
    result = await prepare_model(SimpleNamespace(), SimpleNamespace(), {'model': 'reset'}, prepared)
    assert result['status'] == 'noop'
    assert result['model'] == 'old'
    assert snapshot.receipt == json.loads(json.dumps(receipt))
    assert (snapshot.target, snapshot.target_revision) == ('sid', 4)
    assert all(method == 'GET' and query == owner.wire() for method, _, _, query in cp.calls)
