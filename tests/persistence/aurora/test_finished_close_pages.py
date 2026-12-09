"""Strict bounded command ACKs and no-replay across committed page boundaries."""
import copy
from types import SimpleNamespace

import pytest

from persistence.aurora.coordination_cp import finished_closes as command
from persistence.core.errors import PersistenceError, StoreUnavailable


def ack(*, scanned=64, deleted=1, cursor='key', revision=1):
    return dict(scanned=scanned, deleted=deleted, next_cursor=cursor,
                revisions=dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), revision))


def client(replies):
    calls = []

    def call(path, **body):
        calls.append((path, body))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)

    return SimpleNamespace(call=call, calls=calls)


def test_advancing_literal_utf8_cursor_and_total():
    remote = client([ack(cursor='key\x00a'), ack(cursor='é', revision=8),
                     ack(scanned=0, deleted=0, cursor=None, revision=10)])
    assert command.forget_finished(remote, 7) == 2
    assert [b for _, b in remote.calls] == [
        dict(epoch=7, limit=64, after=None), dict(epoch=7, limit=64, after='key\x00a'),
        dict(epoch=7, limit=64, after='é')]
    assert all(path == command.PATH for path, _ in remote.calls)


@pytest.mark.parametrize('changes', [
    {'deleted': True}, {'scanned': True}, {'deleted': -1}, {'deleted': 65}, {'scanned': 65},
    {'next_cursor': ''}, {'next_cursor': 1}, {'next_cursor': '\ud800'},
    {'next_cursor': 'x'*65537}, {'scanned': 0}, {'revisions': {}},
    {'revisions': dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), 0)},
    {'revisions': dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), 2**63)},
])
def test_malformed_ack_never_replayed(changes):
    remote = client([ack() | changes])
    with pytest.raises(PersistenceError) as caught:
        command.forget_finished(remote, 1)
    assert len(remote.calls) == 1
    assert not getattr(caught.value, 'coordination_retry_safe', False)


@pytest.mark.parametrize('second', [ack(cursor='key', revision=2), ack(cursor='a', revision=2),
                                     ack(cursor='z', revision=1), StoreUnavailable('lost ACK')])
def test_later_page_failure_does_not_restart_or_claim_complete(second):
    remote = client([ack(), second])
    with pytest.raises(PersistenceError) as caught:
        command.forget_finished(remote, 1)
    assert len(remote.calls) == 2
    assert not getattr(caught.value, 'coordination_retry_safe', False)


def test_scan_budget_cannot_be_extended_by_peer_insertions(monkeypatch):
    monkeypatch.setattr(command, 'MAX_SCANNED', 65)
    remote = client([ack(), ack(scanned=1, cursor='z', revision=2)])
    with pytest.raises(PersistenceError):
        command.forget_finished(remote, 1)
    assert len(remote.calls) == 2
    assert remote.calls[-1][1]['limit'] == 1


@pytest.mark.parametrize('reply', [{}, ack() | {'unknown': 1}, ack() | {'revisions': []}])
def test_envelope_is_exact(reply):
    with pytest.raises(PersistenceError):
        command.forget_finished(client([reply]), 1)
