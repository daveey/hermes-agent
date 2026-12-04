"""Public pending-attachment CAS wire contract through the real HTTP transport."""
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from persistence.authority.completions import CurrentRunAttachment, CurrentRunCredential, CurrentRunLease
from persistence.aurora._base import Context
from persistence.aurora._completions import AuroraCompletions
from persistence.core.errors import AuthorityRefusal, NotFound, PermanentStoreError, TransientStoreError
from tests.persistence.aurora import test_completions as helpers

completion_server = helpers.completion_server
UUID = helpers.UUID
NEXT_ID = '22222222-2222-4222-8222-222222222222'
SCOPE = dict(store_id=UUID, session_id='s', card_id='c', job_id='j')
CREDENTIAL = CurrentRunCredential('next-run', 'next-worker', helpers.TOKEN)


def lease():
    attachment = CurrentRunAttachment(UUID, 'work', 's', 'c', 'j', 'old-run', 'old-worker', 7)
    return CurrentRunLease(UUID, attachment, attachment)


def transfer(repo, expected=None, version=8):
    return repo.transfer_current_run(**SCOPE, credential=CREDENTIAL,
                                     expected_card_version=version,
                                     expected_attachment=lease() if expected is None else expected)


def test_read_and_transfer_exact_nested_cas_and_replay(completion_server):
    cp = completion_server
    original = lease()
    cp.result = {"attachment": asdict(original)}
    assert cp.repo.current_run_attachment(**SCOPE) == original
    method, path, query, headers, body = cp.calls[-1]
    assert (method, path) == ('GET', '/v1/cards/c/current-run-attachments/j')
    assert query == dict(profile_name=['work'], store_id=[UUID], session_id=['s'])
    assert headers['Authorization'] == 'Bearer cp-token' and body is None
    with pytest.raises(FrozenInstanceError):
        original.attachment_id = NEXT_ID
    changed = CurrentRunLease(NEXT_ID, original.origin,
                             replace(original.current, run_id='next-run', worker_id='next-worker', card_version=8))
    cp.result = asdict(changed)
    assert transfer(cp.repo) == changed
    method, path, query, headers, body = cp.calls[-1]
    assert (method, path, query) == ('POST', '/v1/cards/c/current-run-attachments/transfer', {})
    assert body == dict(profile_name='work', store_id=UUID, session_id='s', job_id='j',
                        **asdict(CREDENTIAL), expected_card_version=8,
                        expected_attachment=asdict(original))
    # Replay keeps the original result, even after an unrelated card revision.
    assert transfer(cp.repo, expected=changed, version=9) == changed
    assert cp.calls[-1][-1]['expected_attachment'] == asdict(changed)
    assert cp.calls[-1][-1]['expected_card_version'] == 9


def test_read_supports_reader_transfer_refuses_without_http(completion_server):
    cp = completion_server
    reader = AuroraCompletions(Context(cp.backend.transport, cp.scope, True))
    cp.result = {"attachment": asdict(lease())}
    assert reader.current_run_attachment(**SCOPE) == lease()
    count = len(cp.calls)
    with pytest.raises(PermanentStoreError, match='read-only'):
        transfer(reader)
    assert len(cp.calls) == count


def test_read_absence_only_and_encoded_path(completion_server):
    cp = completion_server
    cp.result = {"attachment": None}
    assert cp.repo.current_run_attachment(**SCOPE) is None
    cp.status = 404
    with pytest.raises(AuthorityRefusal, match='current_run_transfer_unavailable'):
        cp.repo.current_run_attachment(**SCOPE)
    cp.status, cp.result = 200, None
    with pytest.raises(PermanentStoreError):
        cp.repo.current_run_attachment(**SCOPE)
    cp.status, cp.result = 409, {'detail': {'reason': 'store_id_mismatch'}}
    with pytest.raises(AuthorityRefusal, match='store_id_mismatch'):
        cp.repo.current_run_attachment(**SCOPE)
    cp.status, cp.result = 200, {"attachment": None}
    assert cp.repo.current_run_attachment(**{**SCOPE, 'card_id': 'c/a', 'job_id': 'j/b'}) is None
    assert cp.calls[-1][1] == '/v1/cards/c%2Fa/current-run-attachments/j%2Fb'
    cp.status = 404
    # A missing mutation endpoint/result is never successful absence.
    with pytest.raises(NotFound):
        transfer(cp.repo)


@pytest.mark.parametrize('nested', ['origin', 'current'])
@pytest.mark.parametrize('field,value', [
    ('store_id', 'other'), ('profile_name', 'other'), ('session_id', 'other'),
    ('card_id', 'other'), ('job_id', 'other'), ('run_id', None), ('worker_id', False),
    ('card_version', True), ('card_version', -1), ('extra', 'invalid'),
])
def test_nested_lease_is_strict_and_scope_bound(completion_server, nested, field, value):
    cp = completion_server
    cp.result = {"attachment": asdict(lease())}
    cp.result["attachment"][nested][field] = value
    with pytest.raises(PermanentStoreError):
        cp.repo.current_run_attachment(**SCOPE)


@pytest.mark.parametrize('change', [dict(attachment_id=None), dict(attachment_id='not-a-uuid'),
    dict(attachment_id=True), dict(extra='invalid'), dict(origin=None), dict(current=[])])
def test_lease_envelope_is_strict(completion_server, change):
    cp = completion_server
    cp.result = {"attachment": {**asdict(lease()), **change}}
    with pytest.raises(PermanentStoreError):
        cp.repo.current_run_attachment(**SCOPE)


@pytest.mark.parametrize('nested,change', [
    ('origin', dict(run_id='different-origin')),
    ('current', dict(run_id='other-run')),
    ('current', dict(worker_id='other-worker')),
    ('current', dict(card_version=9)),
    ('current', dict(session_id='foreign')),
])
def test_transfer_result_cannot_change_origin_or_selected_run(completion_server, nested, change):
    cp = completion_server
    current = replace(lease().current, run_id=CREDENTIAL.run_id, worker_id=CREDENTIAL.worker_id, card_version=8)
    cp.result = asdict(CurrentRunLease(NEXT_ID, lease().origin, current))
    cp.result[nested].update(change)
    with pytest.raises(PermanentStoreError):
        transfer(cp.repo)


@pytest.mark.parametrize('reason', ['card_version_conflict', 'current_run_conflict',
                                   'terminal_attachment_conflict', 'current_run_session_mismatch',
                                   'current_run_attachment_cas_conflict', 'current_run_transfer_unavailable',
                                   'terminal_job_not_pending'])
def test_transfer_preserves_strict_cas_refusals(completion_server, reason):
    cp = completion_server
    cp.status, cp.result = 409, {'detail': {'reason': reason}}
    with pytest.raises(AuthorityRefusal) as caught:
        transfer(cp.repo)
    assert caught.value.reason == reason
    assert cp.calls[-1][-1]['expected_attachment'] == asdict(lease())


def test_read_transport_failure_is_not_absence(completion_server):
    cp = completion_server
    cp.status = 503
    with pytest.raises(TransientStoreError):
        cp.repo.current_run_attachment(**SCOPE)


@pytest.mark.parametrize('version', [7, 8])
def test_attach_replay_preserves_original_version(completion_server, version):
    cp = completion_server
    cp.result = asdict(lease().current)
    result = cp.repo.attach_current_run(**SCOPE,
        credential=CurrentRunCredential('old-run', 'old-worker', helpers.TOKEN), expected_card_version=version)
    assert result == lease().current
    assert cp.calls[-1][-1]['expected_card_version'] == version


@pytest.mark.parametrize('version', [-1, True, 9, '7', None])
def test_attach_rejects_invalid_or_future_stored_version(completion_server, version):
    cp = completion_server
    cp.result = {**asdict(lease().current), 'card_version': version}
    with pytest.raises(PermanentStoreError):
        cp.repo.attach_current_run(**SCOPE,
            credential=CurrentRunCredential('old-run', 'old-worker', helpers.TOKEN), expected_card_version=8)