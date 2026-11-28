"""Only trusted owner configuration can opt new native policies into v2."""
import json

import pytest

from gateway.session_kanban import build_kanban_policy
from hermes_state_runtime import RuntimeStoreError
from tests.gateway.test_session_kanban_capsule_guard import _board


@pytest.mark.parametrize('value', ['invalid', [1], 7])
def test_invalid_kanban_configuration_shape_refuses(tmp_path, monkeypatch, value):
    connection, params, config = _board(tmp_path, monkeypatch)
    with pytest.raises(RuntimeStoreError, match='^usage_protocol_configuration_invalid$'):
        build_kanban_policy(connection, params, dict(config, kanban=value))


@pytest.mark.asyncio
async def test_corrupt_config_cannot_silently_downgrade_new_admission(owner, tmp_path, monkeypatch):
    from gateway.session_kanban import run_task
    from gateway import run
    connection, params, _ = _board(tmp_path, monkeypatch)
    connection.authority = owner
    monkeypatch.setattr(run, '_gateway_config_home', lambda: tmp_path)
    (tmp_path / 'config.yaml').write_text('kanban: [')
    with pytest.raises(RuntimeStoreError, match='^usage_protocol_configuration_unavailable$'):
        await run_task(connection, params)


@pytest.mark.parametrize('value', [True, False, None, '2', 0, 3])
def test_invalid_protocol_configuration_refuses(tmp_path, monkeypatch, value):
    connection, params, config = _board(tmp_path, monkeypatch)
    with pytest.raises(RuntimeStoreError, match='^usage_protocol_configuration_invalid$'):
        build_kanban_policy(connection, params, dict(config, kanban={'usage_protocol': value}))


def test_protocol_two_requires_immutable_identity_without_backfill(tmp_path, monkeypatch):
    from hermes_cli.kanban_db_connect import connect_closing
    connection, params, config = _board(tmp_path, monkeypatch)
    with connect_closing(board='owned') as conn:
        before = '\n'.join(conn.iterdump())
    with pytest.raises(RuntimeStoreError, match='^usage_run_identity_required$'):
        build_kanban_policy(connection, params, dict(config, kanban={'usage_protocol': 2}))
    with connect_closing(board='owned') as conn:
        assert '\n'.join(conn.iterdump()) == before
    policy, _ = build_kanban_policy(connection, params, config)
    assert json.loads(policy.kanban_json).get('usage_protocol', 1) == 1


def test_protocol_two_frozen_from_config_not_caller(tmp_path, monkeypatch):
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db_sync as sync
    connection, params, config = _board(tmp_path, monkeypatch)
    with connect_closing(board='owned') as conn:
        # Disposable staged transport identity, not a production history repair.
        sync.apply_sync_schema_steps(conn)
        conn.execute('UPDATE task_runs SET uid=? WHERE id=?',
                     ('01a20000-0000-7000-8000-000000000002', params['run_id']))
        conn.commit()
    enabled = dict(config, kanban={'usage_protocol': 2})
    policy, _ = build_kanban_policy(connection, params, enabled)
    assert json.loads(policy.kanban_json)['usage_protocol'] == 2
    with pytest.raises(RuntimeStoreError, match='^invalid_params$'):
        build_kanban_policy(connection, dict(params, usage_protocol=2), config)
    later, _ = build_kanban_policy(connection, params, config)
    assert json.loads(later.kanban_json).get('usage_protocol', 1) == 1
    assert json.loads(policy.kanban_json)['usage_protocol'] == 2


@pytest.mark.asyncio
async def test_missing_config_is_unknown_policy_not_evidenced_protocol_one(owner, tmp_path, monkeypatch):
    from gateway.session_kanban import run_task
    from gateway import run
    connection, params, _ = _board(tmp_path, monkeypatch)
    connection.authority = owner
    monkeypatch.setattr(run, '_gateway_config_home', lambda: tmp_path)
    (tmp_path / 'config.yaml').unlink()  # simulate deleted policy after task setup
    assert not (tmp_path / 'config.yaml').exists()
    with pytest.raises(RuntimeStoreError, match='^usage_protocol_configuration_unavailable$'):
        await run_task(connection, params)
    assert not (tmp_path / 'config.yaml').exists()
