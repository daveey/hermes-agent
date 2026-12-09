"""Session hot writers use bounded deltas, never whole-transcript plans."""
import copy

import pytest

from persistence.aurora._lineage import AuroraLineage
from persistence.aurora._sessions import AuroraSessions
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import test_transcript_replace_physical as helpers

cp = helpers.cp
loopback_only = helpers.loopback_only


@pytest.mark.parametrize('operation', ['counter', 'cwd', 'cooldown'])
def test_hot_writers_send_only_changed_cells(cp, operation):
    cp.messages.extend(copy.deepcopy(cp.messages) * 100)
    before = copy.deepcopy((cp.messages, cp.workers, cp.native_lease, cp.sequence))
    if operation == 'counter':
        AuroraLineage(cp.ctx).increment_compression_overload_streak('root')
    elif operation == 'cwd':
        AuroraSessions(cp.ctx).update_cwd('root', '/new')
    else:
        cp.repo.record_compression_cooldown('root', 12.0, 'failure')
    assert (cp.messages, cp.workers, cp.native_lease, cp.sequence) == before
    assert [p for p, _ in cp.requests] == [
        '/v1/coordination/runtime/latest', helpers.PATH+'session/read', helpers.PATH+'session/patch',
    ]
    body = cp.requests[-1][1]
    assert set(body) == {'session_id', 'epoch', 'operation', 'expected_revisions', 'expected_cut',
                         'changes', 'install_id', 'profile_home'}
    assert 1 <= len(body['changes']) <= 7
    assert 'session' not in body and 'messages' not in body and 'workers' not in body


@pytest.mark.parametrize('reply', [
    (200, {'session': None, 'revisions': {}, 'cut': '0'*64}),
    (200, {'session': {}, 'revisions': {'metadata': 2, 'authority': 3, 'ledger': 4, 'workers': 5}, 'cut': '0'*64}),
])
def test_invalid_delta_cut_never_publishes(cp, reply):
    cp.read_reply = reply
    with pytest.raises(PersistenceError):
        AuroraLineage(cp.ctx).increment_compression_overload_streak('root')
    assert cp.commits == 0
    assert not any(p.endswith('/session/patch') for p, _ in cp.requests)
