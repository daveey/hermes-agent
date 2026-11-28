"""Installation alias custody through the real collector and pure reducer. [daveey]"""
import time

import pytest

from hermes_session_state_collect import collect, gateway_aliases
from hermes_session_state_reducer import reduce
from tests.session_state.test_resolution_coverage import _answer
from tests.session_state.test_session_state_unified import _blocked


@pytest.mark.parametrize('named', [False, True])
def test_identity_read_is_explicit_home_scoped(tmp_path, monkeypatch, named):
    root = tmp_path / 'owner'
    root.mkdir()
    (root / 'install_id').write_text('a' * 32)
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    (foreign / 'install_id').write_text('b' * 32)
    monkeypatch.setenv('HERMES_HOME', str(foreign))
    home = root / 'profiles' / 'work' if named else root
    home.mkdir(parents=True, exist_ok=True)
    assert gateway_aliases(home) == ['install:' + 'a' * 32]
    assert not (root / '.install_id.lock').exists()


@pytest.mark.parametrize('value', [None, '', 'malformed', 'a' * 31, '\ufffd'])
def test_absent_or_invalid_identity_is_not_created_or_repaired(tmp_path, value):
    path = tmp_path / 'install_id'
    if value is not None:
        path.write_text(value)
    assert gateway_aliases(tmp_path) == []
    assert path.exists() is (value is not None)
    if value is not None:
        assert path.read_text() == value
    assert not (tmp_path / '.install_id.lock').exists()


@pytest.mark.parametrize('field,value', [('gatewayId', 'install:' + 'b' * 32),
                                        ('profile', 'foreign'), ('board', 'foreign')])
def test_foreign_alias_cannot_be_consumed_as_local_resolution(db, board, tmp_path, field, value):
    (tmp_path / 'install_id').write_text('a' * 32)
    inputs, key = _blocked(db, board)
    inputs['gateway_aliases'] = collect(db, 'chat')['gateway_aliases']
    request = inputs['requests'][0]
    alias = request['aliases'][0]
    alias['gatewayId'] = 'install:' + 'a' * 32
    alias[field] = value
    result = reduce(inputs, now=time.time(), resolutions=[_answer(inputs, key)]).to_dict()
    assert result['cards'][key]['red']
    assert request['requestId'] in {ask['id'] for ask in result['asks']}
    assert result['cards'][key]['resolution'] is None
