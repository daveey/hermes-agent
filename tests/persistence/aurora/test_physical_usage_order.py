"""Shared physical accounting ordering and truthful finite flush barriers."""
from __future__ import annotations

import threading

import pytest

from persistence import ProfileScope
from persistence.aurora import AuroraBackend
from persistence.conversation.usage import UsageDelta
from persistence.core.errors import StoreUnavailable
from tests.persistence.aurora.test_physical_materialization_usage import Wire


def test_flush_covers_an_already_accepted_inflight_delta(tmp_path):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    backend = AuroraBackend(transport=Wire())
    first = backend.open(ProfileScope(tmp_path, 'default')).usage
    second = backend.open(ProfileScope(tmp_path, 'default')).usage
    entered, release = threading.Event(), threading.Event()
    def apply(*args):
        entered.set()
        assert release.wait(5)
    first._apply_delta = apply
    writer = threading.Thread(target=first.queue_usage, args=('sid', UsageDelta()))
    try:
        writer.start()
        assert entered.wait(5)
        assert second.flush_usage(timeout=0.01) is False
        release.set()
        writer.join(5)
        assert not writer.is_alive()
        assert second.flush_usage(timeout=0.1) is True
    finally:
        release.set()
        writer.join(5)
        backend.close()


@pytest.mark.parametrize('failure', [False, True])
def test_handles_share_cas_order_and_failure_barrier(tmp_path, failure):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    backend = AuroraBackend(transport=Wire())
    first = backend.open(ProfileScope(tmp_path, 'default')).usage
    second = backend.open(ProfileScope(tmp_path, 'default')).usage
    entered, release, other_started, other_entered = [threading.Event() for _ in range(4)]
    calls = []
    def apply(sid, delta):
        calls.append(sid)
        if sid == 'first':
            entered.set()
            assert release.wait(5)
            if failure:
                raise StoreUnavailable('unknown-commit')
        else:
            other_entered.set()
    first._apply_delta = apply
    def submit_other():
        other_started.set()
        second.queue_usage('second', UsageDelta())
    a = threading.Thread(target=first.queue_usage, args=('first', UsageDelta()))
    b = threading.Thread(target=submit_other)
    try:
        a.start()
        assert entered.wait(5)
        b.start()
        assert other_started.wait(5)
        assert not other_entered.wait(0.05)
        assert second.flush_usage(timeout=0.01) is False
        release.set()
        a.join(5)
        b.join(5)
        assert not a.is_alive() and not b.is_alive()
        assert calls == ['first', 'second']  # unknown first is never replayed
        assert second.flush_usage(timeout=0.1) is (not failure)
    finally:
        release.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
        backend.close()


def test_auxiliary_and_turn_updates_use_same_order(tmp_path):
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    backend = AuroraBackend(transport=Wire())
    usage = backend.open(ProfileScope(tmp_path, 'default')).usage
    entered, release = threading.Event(), threading.Event()
    def apply(*args):
        entered.set()
        assert release.wait(5)
    usage._apply_delta = apply
    turn = threading.Thread(target=usage.queue_usage, args=('sid', UsageDelta()))
    auxiliary = threading.Thread(target=usage.record_auxiliary_usage, args=('canonical-session', 'speech'))
    try:
        turn.start()
        assert entered.wait(5)
        auxiliary.start()
        assert usage.flush_usage(0.01) is False
        assert not backend.transport.calls
        release.set()
        turn.join(5)
        auxiliary.join(5)
        assert not turn.is_alive() and not auxiliary.is_alive()
        assert len(backend.transport.calls) == 3
        assert usage.flush_usage(0.1)
    finally:
        release.set()
        turn.join(5)
        if auxiliary.ident is not None:
            auxiliary.join(5)
        backend.close()

pytestmark = pytest.mark.usefixtures("physical_owner_enabled")
