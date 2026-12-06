"""Physical admission extras are one CP command, never client-side cancellation."""
import copy
import sqlite3

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence import ProfileScope
from persistence.authority.admissions import ApiTargetClaim, GateRefusal, QueuedFold, QueuedReplacement
from persistence.aurora._admissions import AuroraAdmissions
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError


class Wire:
    def __init__(self, response=None, error=None):
        self.calls = []
        self.error = error
        self.response = response or {'admission': {'seq': 2, 'admission_id': 'new', 'request_id': 'r',
            'principal_id': 'p', 'session_id': 's', 'payload_json': {'text': 'new'}, 'intent': 'queue',
            'status': 'queued', 'outcome': None, 'owner_epoch': 1, 'generation': 0}, 'replayed': False}

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if self.error is not None:
            raise self.error
        if path.endswith('/runtime/admissions/read'):
            row = copy.deepcopy(self.response['admission'])
            if not self.response['replayed']:
                row.update(admission_id='old', request_id='old', seq=1)
            return {'admissions': [row], 'has_more': False, 'next_after_seq': None}
        return copy.deepcopy(self.response)


def repository(tmp_path, monkeypatch, **kwargs):
    def veto(*args, **kwargs):
        raise AssertionError('No SQLite including memory')
    monkeypatch.setattr(sqlite3, 'connect', veto)
    wire = Wire(**kwargs)
    ctx = Context(AuroraTransport(wire), ProfileScope(profile_dir=tmp_path, name='default'), False,
                  coordination_owner=Owner('a'*32, str(tmp_path)))
    return AuroraAdmissions(ctx), wire


@pytest.mark.parametrize('extra, field, expected', [
    ({'replaces': QueuedReplacement('old')}, 'replaces', {'admission_id': 'old'}),
    ({'api_target': ApiTargetClaim({'z': None, 'model': 'λ'}, True)}, 'api_target',
     {'settings': {'z': None, 'model': 'λ'}, 'client_key': True}),
    ({'supersedes': 'old'}, 'supersedes', 'old'),
    ({'fold': QueuedFold('old', frozenset({'skip'}))}, 'fold', {'admission_id': 'old', 'skip_ids': ['skip']}),
    ({'gate': GateRefusal('draining')}, 'gate', {'reason': 'draining', 'field': None, 'detail': None}),
])
def test_extras_one_atomic_public_post(tmp_path, monkeypatch, extra, field, expected):
    repo, wire = repository(tmp_path, monkeypatch)
    row, created = repo.admit(epoch=1, principal_id='p', session_id='s', request_id='r', payload={'text': 'new'}, **extra)
    assert created and row.admission_id == 'new'
    assert len(wire.calls) == 1
    method, path, kwargs = wire.calls[0]
    assert (method, path) == ('POST', '/v1/sessions/s/admissions')
    assert kwargs['body'].get(field) == expected
    assert kwargs['body']['physical_owner'] == {'install_id': 'a'*32, 'profile_home': str(tmp_path)}


@pytest.mark.parametrize('status', [None, 503, 409])
def test_unknown_post_never_cancels_or_replays(tmp_path, monkeypatch, status):
    repo, wire = repository(tmp_path, monkeypatch, error=ControlPlaneError('unknown outcome', status=status))
    with pytest.raises(PersistenceError):
        repo.admit(epoch=1, principal_id='p', session_id='s', request_id='r', payload={}, replaces=QueuedReplacement('old'))
    assert len(wire.calls) == 1 and wire.calls[0][0] == 'POST'


def test_exact_replay_passes_refusal_for_cp_replay_order(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch)
    wire.response['replayed'] = True
    row, created = repo.admit(epoch=1, principal_id='p', session_id='s', request_id='r', payload={},
                              gate=lambda: GateRefusal('draining'), replaces=QueuedReplacement('old'))
    assert not created and row.admission_id == 'new'
    assert len(wire.calls) == 1
