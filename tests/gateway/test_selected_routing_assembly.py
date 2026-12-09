"""Installed assembly selects only explicit, already published custody."""
from unittest.mock import Mock
import pytest

from gateway.config import GatewayConfig, load_gateway_config
from gateway.session_selected_routing import open_selected_routing
from persistence.core.errors import PersistenceError


def test_default_assembly_has_no_physical_io(monkeypatch):
    monkeypatch.setattr('persistence_assembly.open_persistence', Mock(side_effect=AssertionError('I/O')))
    with open_selected_routing(GatewayConfig()) as selected:
        assert selected is None


@pytest.mark.parametrize('spec', [False, {}, 'route', [dict(session_id='x')]])
def test_malformed_selection_is_not_rollback(spec):
    with pytest.raises(PersistenceError):
        with open_selected_routing(GatewayConfig(selected_routing=spec)):
            pytest.fail('invalid selection entered')


def test_nested_yaml_selection_reaches_installed_config(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    (tmp_path/'config.yaml').write_text('gateway:\n  selected_routing:\n    - session_id: literal-id\n      session_key: literal-key\n      source_epoch: 7\n')
    spec = [dict(session_id='literal-id', session_key='literal-key', source_epoch=7)]
    config = load_gateway_config(strict=True)
    assert config.selected_routing == spec
    assert GatewayConfig.from_dict(config.to_dict()).selected_routing == spec
