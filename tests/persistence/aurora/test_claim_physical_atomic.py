"""Physical FIFO claim never substitutes split local observation for an atomic cut."""
import copy
from dataclasses import replace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.authority.admissions import ANY_HEAD, GateRefusal
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora.test_admission_physical_atomic import repository as make_repository


def repository(tmp_path, monkeypatch, **kwargs):
    repo, wire = make_repository(tmp_path, monkeypatch, **kwargs)
    original = wire.request

    def request(method, path, **fields):
        if wire.error is None and path.endswith('/runtime/latest'):
            wire.calls.append((method, path, fields))
            return {'epoch': 1, 'revision': 1, 'instance_id': 'gateway'}
        if wire.error is None and path.endswith('/runtime/admissions/read'):
            wire.calls.append((method, path, fields))
            return {'admissions': [], 'has_more': False, 'next_after_seq': None}
        return original(method, path, **fields)

    wire.request = request
    return repo, wire


@pytest.mark.parametrize('head, field, expected', [
    (None, 'expect_empty', True),
    ('expected', 'head_admission_id', 'expected'),
    (ANY_HEAD, 'expect_empty', False),
])
def test_claim_one_atomic_command_for_all_head_modes(tmp_path, monkeypatch, head, field, expected):
    repo, wire = repository(tmp_path, monkeypatch)
    wire.response = {'admission': None, 'head_changed': True}
    assert repo.claim(epoch=1, session_id='s', head=head) is False
    assert len(wire.calls) == 1
    method, path, kwargs = wire.calls[0]
    assert (method, path) == ('POST', '/v1/sessions/s/admissions/claim')
    assert kwargs['body'].get(field) == expected
    assert kwargs['body']['physical_owner'] == {'install_id': 'a'*32, 'profile_home': str(tmp_path)}


def test_claim_gate_sent_to_cp_so_epoch_wins(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch,
        error=ControlPlaneError('stale', status=409, detail={'detail': {'reason': 'stale_epoch'}}))
    with pytest.raises(AuthorityRefusal) as error:
        repo.claim(epoch=2, session_id='missing', gate=lambda: GateRefusal('draining'))
    assert error.value.reason == 'stale_epoch'
    assert len(wire.calls) == 1
    assert wire.calls[0][2]['body'].get('gate') == {'reason': 'draining', 'field': None, 'detail': None}


@pytest.mark.parametrize('status', [None, 503, 409])
def test_unknown_claim_is_not_replayed_or_replaced_by_reads(tmp_path, monkeypatch, status):
    repo, wire = repository(tmp_path, monkeypatch, error=ControlPlaneError('unknown', status=status))
    with pytest.raises(PersistenceError):
        repo.claim(epoch=1, session_id='s', head=None)
    assert len(wire.calls) == 1 and wire.calls[0][1].endswith('/claim')


def test_empty_claim_still_asks_cp_about_workers(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch,
        error=ControlPlaneError('unknown worker', status=409, detail={'detail': {'reason': 'unknown_execution'}}))
    with pytest.raises(AuthorityRefusal) as error:
        repo.claim(epoch=1, session_id='s', head=None)
    assert error.value.reason == 'unknown_execution'
    assert len(wire.calls) == 1 and wire.calls[0][1].endswith('/claim')


def test_claim_read_only_does_not_evaluate_gate_or_send(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch)
    repo._ctx = replace(repo._ctx, read_only=True)
    observed = []
    with pytest.raises(PersistenceError):
        repo.claim(epoch=1, session_id='s', gate=lambda: observed.append('called'))
    assert observed == [] and wire.calls == []


def test_physical_gate_reason_and_diagnostics_are_preserved(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch,
        error=ControlPlaneError('gate', status=409, detail={'detail': {
            'reason': 'runtime_draining', 'field': 'owner', 'detail': 'drain started',
        }}))
    with pytest.raises(PersistenceError) as error:
        repo.claim(epoch=1, session_id='s', gate=GateRefusal('runtime_draining'))
    assert isinstance(error.value, AuthorityRefusal)
    assert (error.value.reason, error.value.field, error.value.detail) == ('runtime_draining', 'owner', 'drain started')
    assert len(wire.calls) == 1


@pytest.mark.parametrize('status', [400, 409, 422])
@pytest.mark.parametrize('field, expected', [('owner', 'owner'), (None, None), (17, None), ({'owner': 'x'}, None)])
def test_refusal_diagnostic_field_is_typed(tmp_path, monkeypatch, status, field, expected):
    repo, wire = repository(tmp_path, monkeypatch,
        error=ControlPlaneError('gate', status=status, detail={'detail': {
            'reason': 'runtime_draining', 'field': field, 'detail': 'drain started',
        }}))
    with pytest.raises(AuthorityRefusal) as error:
        repo.claim(epoch=1, session_id='s')
    assert (error.value.reason, error.value.field, error.value.detail) == ('runtime_draining', expected, 'drain started')
    assert len(wire.calls) == 1


def test_successful_claim_preserves_rollback_witness(tmp_path, monkeypatch):
    repo, wire = repository(tmp_path, monkeypatch)
    row = copy.deepcopy(wire.response['admission'])
    row.update(status='started', generation=5, transcript_mark=47, queued_owner_epoch=None)
    wire.response = {'admission': row}
    claimed = repo.claim(epoch=1, session_id='s')
    assert claimed.admission_id == 'new'
    assert claimed.generation == 5 and claimed.transcript_mark == 47
    assert claimed.queued_owner_epoch is None
    assert len(wire.calls) == 1
