"""Physical admission reads have exact scope, keyset order and no label fallback."""
import pytest

import tests.persistence.aurora.test_runtime_physical as helpers
from persistence.aurora._runtime_physical import admissions
from persistence.core.errors import PermanentStoreError

no_sqlite = helpers.no_sqlite


@pytest.mark.parametrize('reply', [None, {}, {'admissions': [], 'has_more': True, 'next_after_seq': None},
    {'admissions': [], 'has_more': False, 'next_after_seq': 4},
    {'admissions': [{'seq': True, 'admission_id': 'a'}], 'has_more': False, 'next_after_seq': None},
    {'admissions': [{'seq': 2, 'admission_id': 'a'}, {'seq': 1, 'admission_id': 'b'}], 'has_more': False, 'next_after_seq': None},
    {'admissions': [{'seq': 2, 'admission_id': 'a'}], 'has_more': True, 'next_after_seq': 3},
])
def test_malformed_scope_page_is_not_empty_or_retried(tmp_path, reply):
    runtime, wire = helpers.runtime(tmp_path, [reply])
    with pytest.raises(PermanentStoreError):
        admissions(runtime._ctx)
    assert len(wire.calls) == 1
    assert wire.calls[0][1] == '/v1/coordination/runtime/admissions/read'


def test_keyset_filters_frozen_and_owner_not_profile_label(tmp_path):
    runtime, wire = helpers.runtime(tmp_path, [
        {'admissions': [{'seq': 1, 'admission_id': 'a'}], 'has_more': True, 'next_after_seq': 1},
        {'admissions': [{'seq': 3, 'admission_id': 'b'}], 'has_more': False, 'next_after_seq': None},
    ])
    assert [r['admission_id'] for r in admissions(runtime._ctx, session_id='session', statuses=iter(['started']))] == ['a', 'b']
    for _, _, kwargs in wire.calls:
        assert kwargs['body']['install_id'] == 'a'*32 and kwargs['body']['profile_home'] == str(tmp_path)
        assert kwargs['body']['statuses'] == ['started'] and 'profile_name' not in kwargs['body']
    assert wire.calls[1][2]['body']['after_seq'] == 1
