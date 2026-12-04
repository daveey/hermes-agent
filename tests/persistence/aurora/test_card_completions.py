"""Fail-closed wire acquisition for exact-scope coherent CP card reads."""
from dataclasses import asdict

import pytest

from persistence.authority.completions import CurrentRunCredential
from persistence.core.errors import PermanentStoreError
from tests.persistence.aurora import test_completions as helpers

completion_server = helpers.completion_server
UUID = helpers.UUID


def cut():
    return dict(store_id=UUID, profile_name='work', session_id='s', card_id='c', revision=7,
                card={'id': 'c', 'version': 7}, runs=[], events=[], holds=[], asks=[],
                runs_complete=True, events_complete=True)


def test_snapshot_scope_transport_readonly_and_attachment(completion_server):
    cp = completion_server
    cp.result = cut()
    view = cp.repo.card_snapshot(store_id=UUID, session_id='s', card_id='c')
    assert view.revision == 7 and view.runs == ()
    method, path, query, headers, body = cp.calls[-1]
    assert method == 'GET' and path == '/v1/cards/c/completion-snapshot'
    assert query == {'store_id': [UUID], 'profile_name': ['work'], 'session_id': ['s']}
    assert headers['Authorization'] == 'Bearer cp-token' and body is None
    credential = CurrentRunCredential(UUID, 'worker', helpers.TOKEN)
    assert helpers.TOKEN not in repr(credential)
    cp.result = dict(store_id=UUID, profile_name='work', session_id='s', card_id='c',
                     job_id='j', run_id=UUID, worker_id='worker', card_version=7)
    attached = cp.repo.attach_current_run(store_id=UUID, session_id='s', card_id='c', job_id='j',
                                         credential=credential, expected_card_version=7)
    assert asdict(attached) == cp.result
    assert cp.calls[-1][-1] == dict(store_id=UUID, profile_name='work', session_id='s',
                                   job_id='j', expected_card_version=7, **asdict(credential))
    from persistence.aurora._base import Context
    from persistence.aurora._completions import AuroraCompletions
    reader = AuroraCompletions(Context(cp.backend.transport, cp.scope, True))
    cp.result = cut()
    assert reader.card_snapshot(store_id=UUID, session_id='s', card_id='c').revision == 7
    count = len(cp.calls)
    with pytest.raises(PermanentStoreError, match='read-only'):
        reader.attach_current_run(store_id=UUID, session_id='s', card_id='c', job_id='j',
                                  credential=credential, expected_card_version=7)
    assert len(cp.calls) == count


@pytest.mark.parametrize('change', [dict(session_id='foreign'), dict(store_id='foreign'),
    dict(profile_name='other'), dict(card_id='other'), dict(revision=True),
    dict(events_complete=False), dict(runs_complete=False), dict(events=[{'card_id': 'other'}]),
    dict(card={'id': 'c', 'version': 8}), dict(asks=None)])
def test_snapshot_malformed_or_partial_is_not_empty(completion_server, change):
    cp = completion_server
    cp.result = {**cut(), **change}
    with pytest.raises(PermanentStoreError):
        cp.repo.card_snapshot(store_id=UUID, session_id='s', card_id='c')


def test_missing_snapshot_and_foreign_attachment_refuse(completion_server):
    cp = completion_server
    cp.status = 404
    with pytest.raises(PermanentStoreError):
        cp.repo.card_snapshot(store_id=UUID, session_id='s', card_id='c')
    cp.status = 200
    cp.result = dict(store_id=UUID, profile_name='work', session_id='foreign', card_id='c',
                     job_id='j', run_id=UUID, worker_id='worker', card_version=7)
    with pytest.raises(PermanentStoreError, match='foreign'):
        cp.repo.attach_current_run(store_id=UUID, session_id='s', card_id='c', job_id='j',
            credential=CurrentRunCredential(UUID, 'worker', 'token'), expected_card_version=7)
