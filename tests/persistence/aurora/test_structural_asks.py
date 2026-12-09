"""Strict structural-witness wire acquisition; the PostgreSQL proofs live in CP."""
import hashlib
import json
from dataclasses import asdict, replace

import pytest

from persistence.authority.completions import CurrentRunCredential
from persistence.core.errors import AuthorityRefusal, PermanentStoreError
from tests.persistence.aurora import test_completions as helpers

completion_server = helpers.completion_server
ID = helpers.UUID
PAYLOAD = '{"ask":{"question":"Set up?","ask_kind":"user_terminal"}}'


def witness():
    return dict(store_id=ID, profile_name='work', session_id='s', card_id='c', run_id=ID,
        job_id='j', request_key='key', payload_digest=hashlib.sha256(json.dumps(PAYLOAD,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest(), hold_id=ID,
        ask_id='ask', card_version=8, hold_digest='a'*64, ask_digest='b'*64)


def scope():
    return dict(store_id=ID, session_id='s', card_id='c', run_id=ID, job_id='j', request_key='key')


def create(repo):
    args = scope()
    args.pop('run_id')
    return repo.create_structural_ask(**args, payload_json=PAYLOAD,
        credential=CurrentRunCredential(ID, 'worker', helpers.TOKEN), expected_card_version=7)


def test_public_structural_wire_recovery_compensation(completion_server):
    cp = completion_server
    cp.result = witness()
    w = create(cp.repo)
    assert asdict(w) == witness()
    method, path, query, headers, body = cp.calls[-1]
    assert method == 'POST' and path == '/v1/cards/c/structural-ask-requests' and not query
    assert headers['Authorization'] == 'Bearer cp-token' and body['payload_json'] == PAYLOAD
    assert body['request_key'] == 'key' and body['lease_token'] == helpers.TOKEN
    cp.result = {'witness': witness(), 'compensated': False}
    assert cp.repo.structural_ask(**scope()).witness == w
    assert helpers.TOKEN not in str(cp.calls[-1])
    cp.result = {'witness': witness(), 'state': 'compensated', 'execution_authorized': False}
    result = cp.repo.compensate_structural_ask(witness=w)
    assert result.witness == w and result.execution_authorized is False
    assert cp.calls[-1][-1] == {'profile_name': 'work', 'witness': witness()}
    with pytest.raises(AuthorityRefusal):
        cp.repo.compensate_structural_ask(witness=replace(w, profile_name='foreign'))
    cp.result = {'witness': None, 'compensated': False}
    assert cp.repo.structural_ask(**scope()).witness is None
    cp.status = 404
    with pytest.raises(AuthorityRefusal):
        cp.repo.structural_ask(**scope())


@pytest.mark.parametrize('change', [dict(session_id='foreign'), dict(profile_name='other'),
    dict(store_id='wrong'), dict(run_id='wrong'), dict(card_id='other'), dict(job_id='other'),
    dict(request_key='other'), dict(hold_id='wrong'), dict(ask_id=''), dict(card_version=True),
    dict(card_version=-1), dict(payload_digest='c'*64), dict(hold_digest='bad'), dict(ask_digest='bad')])
def test_foreign_or_malformed_witness_is_never_acquired(completion_server, change):
    completion_server.result = {**witness(), **change}
    with pytest.raises(PermanentStoreError):
        create(completion_server.repo)


@pytest.mark.parametrize('reply', [{'witness': None, 'compensated': True},
    {'witness': None, 'compensated': 0}, {'witness': None}, {'witness': None, 'compensated': False, 'extra': True}])
def test_malformed_absence_is_not_safe_absence(completion_server, reply):
    completion_server.result = reply
    with pytest.raises(PermanentStoreError):
        completion_server.repo.structural_ask(**scope())


@pytest.mark.parametrize('kind', ['sqlite', 'in_memory'])
def test_local_structural_apis_never_acquire_authority(tmp_path, kind):
    from persistence import ProfileScope
    from persistence.core.errors import CapabilityUnsupported
    from tests._fixtures.persistence_sqlite import SQLiteBackend
    from tests.contracts._reference import InMemoryBackend
    from persistence.authority.completions import StructuralAskWitness
    backend = SQLiteBackend({str(tmp_path): tmp_path/'state.db'}) if kind == 'sqlite' else InMemoryBackend()
    try:
        repo = backend.open(ProfileScope(tmp_path, 'work')).completions
        for call in (lambda: create(repo), lambda: repo.structural_ask(**scope()),
                     lambda: repo.compensate_structural_ask(witness=StructuralAskWitness(**witness()))):
            with pytest.raises(CapabilityUnsupported):
                call()
    finally:
        backend.close()


@pytest.mark.parametrize('authorized', [True, 0, None, 'false'])
def test_compensation_never_accepts_execution_authority(completion_server, authorized):
    completion_server.result = witness()
    w = create(completion_server.repo)
    completion_server.result = {'witness': witness(), 'state': 'compensated', 'execution_authorized': authorized}
    with pytest.raises(PermanentStoreError):
        completion_server.repo.compensate_structural_ask(witness=w)
