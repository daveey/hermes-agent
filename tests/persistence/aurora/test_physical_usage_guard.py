"""Accounting creation is owned CREATE/KEEP, never an uncertain delta retry."""
import pytest

from persistence.conversation.usage import UsageDelta
from persistence.core.errors import AuthorityRefusal, StoreUnavailable
from persistence.core.identity import SessionId
from tests.persistence.aurora import test_physical_materialization_usage as helpers

opened = helpers.opened


@pytest.mark.parametrize('source_name', [None, 'cli'])
def test_missing_accounting_row_uses_owned_creation_guard(opened, source_name):
    store, wire = opened
    wire.value['sessions'] = []
    request = wire.request
    def materialize(method, path, **kwargs):
        if method == 'PUT':
            wire.value['sessions'] = [helpers.source()]
        return request(method, path, **kwargs)
    wire.request = materialize
    store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(source=source_name))
    assert store.usage.flush_usage()
    assert [method for method, _, _, _ in wire.calls] == ['POST', 'POST', 'POST', 'PUT', 'POST', 'POST']
    put = next(call for call in wire.calls if call[0] == 'PUT')
    assert put[2]['source'] == (source_name or 'unknown')
    assert put[2]['physical_owner']['profile_home'] == str(store.scope.profile_dir)
    assert wire.calls[-1][2]['expected_state_version'] == 7
    assert wire.calls[-1][2].get('source') == source_name


def test_missing_auxiliary_never_creates_or_writes(opened):
    store, wire = opened
    wire.value['sessions'] = []
    store.usage.record_auxiliary_usage(SessionId('canonical-session'), 'speech')
    assert len(wire.calls) == 2
    assert all(path.endswith(('/latest', '/usage/read')) for _, path, _, _ in wire.calls)


@pytest.mark.parametrize('outcome', ['unknown_create', 'deleted_after_cut'])
def test_missing_guard_never_replays_uncertain_create_or_deleted_update(opened, outcome):
    store, wire = opened
    wire.value['sessions'] = []
    request = wire.request
    def boundary(method, path, **kwargs):
        if method == 'PUT':
            if outcome == 'unknown_create':
                wire.calls.append((method, path, kwargs['body'], None))
                raise StoreUnavailable('unknown create')
            wire.value['sessions'] = [helpers.source()]
        if path.endswith('/usage'):
            wire.error = AuthorityRefusal('not_found')
        return request(method, path, **kwargs)
    wire.request = boundary
    store.usage.queue_usage(SessionId('canonical-session'), UsageDelta(source='cli'))
    assert not store.usage.flush_usage()
    assert sum(method == 'PUT' for method, _, _, _ in wire.calls) == 1
    assert sum(path.endswith('/usage') for _, path, _, _ in wire.calls) == int(outcome == 'deleted_after_cut')
