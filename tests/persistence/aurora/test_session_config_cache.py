"""Verified immutable configs avoid repeated HTTP, without caching failed reads."""
from copy import deepcopy
import hashlib
from unittest.mock import Mock

import pytest

from persistence.aurora import _session_configs
from persistence.aurora._session_configs import SessionConfigs, canonical
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import StoreUnavailable


def response(config):
    key = hashlib.sha256(canonical(config).encode('utf-8')).hexdigest()
    return key, {'config_hash': key, 'config': deepcopy(config)}


@pytest.fixture(autouse=True)
def isolated_cache():
    # The cache is process-wide, like the gateway's many short-lived adapters.
    cache = getattr(_session_configs, '_GET_CACHE', {})
    cache.clear()
    yield
    cache.clear()


def test_verified_get_is_shared_owner_scoped_and_returns_independent_copies():
    key, wire = response({'nested': {'values': [1, 'é']}})
    owner = Owner('a' * 32, '/fixture')
    transport = Mock()
    transport.request.return_value = wire
    first = SessionConfigs(transport, owner).get(key)
    first['nested']['values'].append('caller mutation')
    wire['config']['nested']['values'].append('transport mutation')
    other_transport = Mock()
    assert SessionConfigs(other_transport, owner).get(key) == {'nested': {'values': [1, 'é']}}
    other_transport.request.assert_not_called()
    transport.request.assert_called_once_with(
        'GET', '/v1/state/session-configs/' + key, query=owner.wire())
    for foreign in (Owner('b' * 32, '/fixture'), Owner('a' * 32, '/other')):
        other_transport.request.return_value = response({'nested': {'values': [1, 'é']}})[1]
        assert SessionConfigs(other_transport, foreign).get(key) == {'nested': {'values': [1, 'é']}}
    assert other_transport.request.call_count == 2


@pytest.mark.parametrize('failure', [None, {}, {'config_hash': 'wrong', 'config': {}},
                                   {'config_hash': 'same', 'config': {'bad': True}},
                                   StoreUnavailable('transport failed')])
def test_missing_invalid_and_error_results_are_retried(failure):
    key, wire = response({'retry': True})
    if isinstance(failure, dict) and failure.get('config_hash') == 'same':
        failure['config_hash'] = key
    transport = Mock()
    transport.request.side_effect = [failure, wire]
    configs = SessionConfigs(transport, Owner('a' * 32, '/fixture'))
    with pytest.raises(StoreUnavailable):
        configs.get(key)
    assert configs.get(key) == {'retry': True}
    assert configs.get(key) == {'retry': True}
    assert transport.request.call_count == 2


def test_cache_is_bounded_and_evicts_least_recently_used():
    transport = Mock()
    configs = SessionConfigs(transport, Owner('a' * 32, '/fixture'))
    entries = [response({'index': n}) for n in range(2049)]
    for key, wire in entries[:2048]:
        transport.request.return_value = wire
        configs.get(key)
    # Refresh the oldest entry; the second-oldest must now be evicted.
    assert configs.get(entries[0][0]) == {'index': 0}
    transport.request.return_value = entries[-1][1]
    configs.get(entries[-1][0])
    assert transport.request.call_count == 2049
    assert configs.get(entries[0][0]) == {'index': 0}
    assert configs.get(entries[2][0]) == {'index': 2}
    assert transport.request.call_count == 2049
    transport.request.return_value = entries[1][1]
    assert configs.get(entries[1][0]) == {'index': 1}
    assert transport.request.call_count == 2050
