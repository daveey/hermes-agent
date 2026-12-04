"""Canonical immediate continue must not bypass advertised custody.

Timed continuation was retired on main; typed waits own parked execution.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_aurora_tools as tools
from tests.hermes_cli.test_worker_child_settlement import ENV, TOKEN


@pytest.mark.parametrize('adapter', ['control_plane', 'aurora_kanban'])
@pytest.mark.parametrize('fault', ['partial', 'unsupported', 'missing_lease', 'foreign_card', 'transport', 'immediate'])
def test_continue_advertisement_never_writes_legacy(monkeypatch, adapter, fault):
    from hermes_cli.control_plane import ControlPlaneClient
    from hermes_cli.aurora_kanban import AuroraKanbanClient
    client = (ControlPlaneClient if adapter == 'control_plane' else AuroraKanbanClient)('http://cp.example')
    env = dict(ENV, HERMES_CONTROL_PLANE_LEASE_TOKEN=TOKEN)
    if fault == 'partial': env.pop('HERMES_CHILD_SETTLEMENT_SOCKET')
    if fault == 'unsupported': env['HERMES_CHILD_SETTLEMENT_PROTOCOL'] = 'unsupported'
    if fault == 'missing_lease': env.pop('HERMES_CONTROL_PLANE_LEASE_TOKEN')
    if fault == 'foreign_card': env['HERMES_CONTROL_PLANE_CARD_ID'] = 'foreign'
    def unexpected_refusal(*a, **k):
        pytest.fail('advertised continuation reached canonical legacy refusal/read path')
    monkeypatch.setattr(tools, '_continue_refusal', unexpected_refusal)
    def forbidden(*a, **k): pytest.fail('advertised continuation used legacy mutation')
    monkeypatch.setattr(client, 'request' if adapter == 'control_plane' else '_request', forbidden)
    with pytest.raises(RuntimeError, match='immediate child continuation settlement unsupported'):
        tools._tool_continue(dict(checkpoint='saved'), cli=client, tid='card-fixture', default_tid='card-fixture', actor='fixture', env=env)


@pytest.mark.parametrize('key,value', [('resume_after_seconds', 0), ('resume_after_seconds', 60), ('wait', {'kind':'clock'}), ('watch', False)])
def test_retired_parked_continue_refused_before_bridge(monkeypatch, key, value):
    def forbidden(*a, **k): pytest.fail('retired arguments reached a mutation or bridge')
    monkeypatch.setattr('hermes_cli.worker_child_settlement.child_settlement', forbidden)
    class NoMutationClient:
        comment = staticmethod(forbidden)
        patch_card = staticmethod(forbidden)
    response = json.loads(tools._tool_continue(dict(checkpoint='saved', **{key:value}), cli=NoMutationClient(), tid='card-fixture', default_tid='card-fixture', actor='fixture', env=ENV))
    assert response['ok'] is False
    assert 'kanban_wait' in response['error']
