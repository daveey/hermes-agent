"""Archived-cell selection cannot be re-enabled by former rollout inputs."""
from unittest.mock import Mock

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.aurora._transport import AuroraTransport


@pytest.mark.parametrize('override', [None, '1', 'true', '0', 'false'])
@pytest.mark.parametrize('primary', ['0', '1'])
def test_retired_selector_never_reads_policy_or_cells(tmp_path, monkeypatch, override, primary):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', primary)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    if override is not None:
        monkeypatch.setenv('HERMES_AURORA_PHYSICAL_OWNER', override)
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    (tmp_path / 'aurora-cp.env').write_text('HERMES_AURORA_PHYSICAL_OWNER=1\n')
    client = Mock()
    backend = AuroraBackend(transport=AuroraTransport(client=client))
    try:
        scope = ProfileScope(tmp_path, 'default')
        store = backend.open(scope)
        selected = backend.open_physical(scope)
        assert store.sessions._ctx.coordination_owner is None
        assert selected.sessions._ctx.coordination_owner is None
        assert store.runtime._ctx.runtime_scope.profile_home == str(tmp_path)
        assert selected.serves_same_store(store)
        assert backend.physical_owner_enabled(scope) is False
        client.request.assert_not_called()
        assert not list(tmp_path.glob('*.db'))
    finally:
        backend.close()
