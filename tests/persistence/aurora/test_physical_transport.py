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


@pytest.mark.parametrize('path,body', [
    ('/v1/runtime/recover', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('/v1/coordination/runtime/latest', {'install_id': 'a'*32, 'profile_home': '/fixture'}),
    ('/v1/sessions/canonical/admissions', {'epoch': 7,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('/v1/sessions/canonical/lifecycle-state', {
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture', 'epoch': 7}}),
])
def test_existing_physical_envelopes_forward_unchanged(path, body):
    wire = Wire()
    transport = PhysicalTransport(wire, Owner('a'*32, '/fixture'))
    assert transport.request('POST', path, body=body, entity_id='canonical') == {'fixture': 'ack'}
    assert wire.calls == [('POST', path, {'body': body, 'query': None, 'entity_id': 'canonical'})]
    transport.close()
    with pytest.raises(StoreUnavailable):
        transport.request('POST', path, body=body)
    assert len(wire.calls) == 1


@pytest.mark.parametrize('path,body', [
    ('/v1/runtime/epochs', {'profile_name': 'default'}),
    ('/v1/runtime/recover', {'epoch': True,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('/v1/runtime/recover', {'epoch': 1,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/other'}}),
    ('/v1/runtime/recover', {'epoch': 1, 'profile_name': 'default'}),
    ('/v1/usage/totals', None),
    ('/v1/coordination/runtime/latest', {'install_id': 'b'*32, 'profile_home': '/fixture'}),
    ('/v1/coordination/runtime/latest', {'install_id': 'a'*32, 'profile_home': '/other'}),
    ('/v1/sessions/canonical', {'profile_name': 'default'}),
    ('/v1/sessions/canonical/admissions', {'epoch': 1,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/other'}}),
    ('/v1/sessions/canonical/admissions', {'epoch': True,
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture'}}),
    ('/v1/sessions/canonical/lifecycle-state', {
        'physical_owner': {'install_id': 'a'*32, 'profile_home': '/fixture', 'epoch': 0}}),
])
def test_unowned_foreign_or_unfenced_routes_refuse_without_transport(path, body):
    wire = Wire()
    transport = PhysicalTransport(wire, Owner('a'*32, '/fixture'))
    with pytest.raises(CapabilityUnsupported):
        transport.request('POST', path, body=body)
    assert wire.calls == []
