"""The physical public adapter must reject unowned legacy requests before I/O."""
import pytest

from persistence.aurora.coordination_cp.transaction import Owner
from persistence.aurora.coordination_cp.transport import PhysicalTransport
from persistence.core.errors import CapabilityUnsupported, StoreUnavailable


class Wire:
    base_url = 'http://127.0.0.1:4'

    def __init__(self):
        self.calls = []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return {'fixture': 'ack'}


@pytest.mark.parametrize('method,path,body', [
    ('POST', '/v1/runtime/recover', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/coordination/runtime/latest', {'install_id': 'a'*32, 'profile_home': '/fixture'}),
    ('POST', '/v1/sessions/canonical/admissions', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/sessions/canonical/lifecycle-state', {
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture', 'epoch': 7}}),
    ('PATCH', '/v1/admissions/adm-1', {'epoch': 7, 'status': 'terminal', 'outcome': 'completed',
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/admissions/adm-1/return-claim', {'epoch': 7, 'generation': 1,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
])
def test_existing_physical_envelopes_forward_unchanged(method, path, body):
    wire = Wire()
    transport = PhysicalTransport(wire, Owner('a'*32, '/fixture'))
    assert transport.request(method, path, body=body, entity_id='canonical') == {'fixture': 'ack'}
    assert wire.calls == [(method, path, {'body': body, 'query': None, 'entity_id': 'canonical'})]
    transport.close()
    with pytest.raises(StoreUnavailable):
        transport.request(method, path, body=body)
    assert len(wire.calls) == 1


@pytest.mark.parametrize('method,path,body', [
    ('POST', '/v1/runtime/epochs', {'profile_name': 'default'}),
    ('POST', '/v1/runtime/recover', {'epoch': True,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/runtime/recover', {'epoch': 1,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/other'}}),
    ('POST', '/v1/runtime/recover', {'epoch': 1, 'profile_name': 'default'}),
    ('POST', '/v1/usage/totals', None),
    ('POST', '/v1/coordination/runtime/latest', {'install_id': 'b'*32, 'profile_home': '/fixture'}),
    ('POST', '/v1/coordination/runtime/latest', {'install_id': 'a'*32, 'profile_home': '/other'}),
    ('POST', '/v1/sessions/canonical', {'profile_name': 'default'}),
    ('POST', '/v1/sessions/canonical/admissions', {'epoch': 1,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/other'}}),
    ('POST', '/v1/sessions/canonical/admissions', {'epoch': True,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/sessions/canonical/lifecycle-state', {
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture', 'epoch': 0}}),
    ('GET', '/v1/admissions/adm-1', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('GET', '/v1/admissions/adm-1/original', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('PATCH', '/v1/admissions/adm-1', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/other'}}),
    ('PATCH', '/v1/admissions/adm-1', {'epoch': 0,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('POST', '/v1/admissions/adm-1/return-claim', {'epoch': 7, 'generation': 1, 'profile_name': 'default'}),
    ('POST', '/v1/sessions/canonical/turn-lease', {'holder': 'h1', 'ttl_seconds': 60.0}),
])
def test_unowned_foreign_or_unfenced_routes_refuse_without_transport(method, path, body):
    wire = Wire()
    transport = PhysicalTransport(wire, Owner('a'*32, '/fixture'))
    with pytest.raises(CapabilityUnsupported):
        transport.request(method, path, body=body)
    assert wire.calls == []
