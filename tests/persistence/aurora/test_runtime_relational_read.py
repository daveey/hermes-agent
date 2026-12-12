"""Runtime reads survive removal of every original-cell route."""
from types import SimpleNamespace

from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.aurora.coordination_cp.transport import PhysicalTransport
from persistence.aurora.coordination_cp.typed_legacy_runtime import observe


def test_profile_scoped_relational_row_needs_no_adoption_marker():
    owner = Owner('a' * 32, '/fixture/home')
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        assert (method, path) == ('GET', '/v1/sessions/root%2Fchild')
        assert kwargs['query'] == {'profile_name': 'default'}
        return dict(session=dict(id='root/child', profile_name='default', source='desktop',
            started_at='2026-12-04T00:00:00+00:00', ended_at=None,
            metadata=dict(session_key='route', chat_id='root', user_id='owner')),
            lineage_ids=['root/child'])

    transport = PhysicalTransport(AuroraTransport(client=SimpleNamespace(request=request)), owner)
    observation = observe(SimpleNamespace(profile='default', transport=transport, coordination_owner=owner), 'root/child')
    assert observation.record.session_key == 'route'
    assert observation.record.chat_id == 'root'
    assert observation.exact_originals_available is False
    assert len(calls) == 1

import pytest
from persistence.core.errors import CapabilityUnsupported


@pytest.mark.parametrize('method,path,query', [
    ('GET', '/v1/sessions/root/messages', {'profile_name': 'default'}),
    ('GET', '/v1/sessions/root', {}),
    ('GET', '/v1/sessions/root', {'profile_name': ''}),
    ('POST', '/v1/sessions/root', {'profile_name': 'default'}),
])
def test_relational_observation_does_not_open_other_routes(method, path, query):
    def request(*args, **kwargs):
        pytest.fail('unscoped or non-observational request reached network')

    transport = PhysicalTransport(SimpleNamespace(request=request), Owner('a' * 32, '/fixture/home'))
    with pytest.raises(CapabilityUnsupported):
        transport.request(method, path, query=query)
