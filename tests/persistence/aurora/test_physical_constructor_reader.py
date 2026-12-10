"""Public selected-home reader against the existing original-record TCP wire."""
import pytest

from persistence.aurora import AuroraBackend
from persistence.aurora import _backend
from persistence.core.errors import CapabilityUnsupported
from persistence_assembly import open_persistence_reader
from tests.persistence.aurora import test_session_records_physical as records

cp = records.cp


def selected_home(cp):
    home = cp.ctx.scope.profile_dir
    home.mkdir(parents=True)
    (home / 'install_id').write_text('b'*32+'\n')
    (home / 'config.yaml').write_text('persistence:\n  provider: aurora\n')
    return home


def test_selected_home_reader_retains_canonical_id_and_never_allocates_epoch(cp, monkeypatch):
    home = selected_home(cp)
    cp.rows = [records.row('canonical-session-id', profile_name='original-logical-label',
                           title='exact original title')]
    monkeypatch.setattr(_backend, 'AuroraTransport', lambda: cp.ctx.transport)
    with open_persistence_reader(home) as reader:
        assert reader.read_only
        assert reader.sessions._ctx.coordination_owner is not None
        row = reader.sessions.list_row('canonical-session-id')
        assert row.session_id == 'canonical-session-id'
        assert row.title == 'exact original title'
    assert cp.requests == [(records.PATH, dict(install_id='b'*32,
        profile_home=str(home), session_id='canonical-session-id'))]
    assert not (home / 'state.db').exists()
    assert not (home / 'aurora-coordination.db').exists()


@pytest.mark.parametrize('operation', ['counters', 'billing', 'analytics'])
def test_unported_label_routes_refuse_before_transport_not_cross_home_data(cp, operation):
    selected_home(cp)
    backend = AuroraBackend(transport=cp.ctx.transport)
    try:
        store = backend.open(cp.ctx.scope)
        with pytest.raises(CapabilityUnsupported):
            if operation == 'counters':
                store.usage.usage_counters()
            elif operation == 'billing':
                store.usage.set_billing_route('canonical-session-id', provider='p', base_url='u')
            else:
                store.usage_analytics.daily_usage(started_after=0)
        assert cp.requests == []
    finally:
        backend.close()

pytestmark = pytest.mark.usefixtures("physical_owner_enabled")
