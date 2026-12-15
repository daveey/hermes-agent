"""Committed row-independent projections must survive a failed session read."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway.session_contract import SessionRef
from gateway.session_mutations import _POLICY, _project_result
from tests.gateway.test_aurora_cold_session_mutations import _make_authority


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['delete', 'import', 'branch'])
async def test_row_independent_projection_needs_no_generation_read(tmp_path, monkeypatch, operation):
    authority, store, _ = _make_authority(tmp_path, None)
    store.sessions.get.side_effect = AssertionError('unneeded post-commit read')
    retire = Mock()
    restore = Mock()
    install = Mock()
    monkeypatch.setattr('gateway.session_mutations.retire_live_sessions', retire)
    monkeypatch.setattr('gateway.session_local_recovery.restore_local_session', restore)
    monkeypatch.setattr('gateway.session_local_mcp.install_editor_mcp', install)
    result = {'deleted_ids': ['source'], 'branched_session_id': 'child'}
    servers = {} if operation == 'branch' else None
    live = SimpleNamespace(event_stream=SimpleNamespace(publish=Mock()), agent=None)
    await _project_result(authority, SessionRef('default', 'source'), live,
                          {'operation': operation}, result, servers, applied=False)
    if operation == 'delete':
        retire.assert_called_once_with(authority, ['source'], require_fence=True)
    elif operation == 'branch':
        install.assert_called_once_with(authority, 'child', {})
        restore.assert_called_once_with(authority, 'child')
    store.sessions.get.assert_not_called()
    live.event_stream.publish.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', [*sorted(_POLICY), 'reset', 'compress', 'rewind'])
@pytest.mark.parametrize('generation', [1, 2])
async def test_generation_bound_projection_keeps_its_fence(tmp_path, monkeypatch, operation, generation):
    authority, store, _ = _make_authority(tmp_path, SimpleNamespace(runtime_generation=generation))
    project = Mock()
    monkeypatch.setattr('gateway.session_mutations._project_committed', project)
    await _project_result(authority, SessionRef('default', 'source'), None,
                          {'operation': operation}, {'execution_generation': 2}, None, applied=False)
    store.sessions.get.assert_called_once_with('source')
    assert project.call_count == int(generation == 2)
