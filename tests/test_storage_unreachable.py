"""Proven transport failures, not prose or every StoreUnavailable, can continue a turn."""
import errno
import sqlite3
from urllib.error import URLError

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.core.errors import STORE_FAILURES, AuthorityRefusal, CorruptStoreError, DiskFull, StoreContention, StoreUnavailable
from storage_errors import classify_persistence_error, is_backend_unreachable


def _wrapped(inner):
    transport = ControlPlaneError('opaque control plane failure')
    transport.__cause__ = URLError(inner)
    outer = StoreUnavailable('opaque store failure')
    outer.__cause__ = transport
    return outer


@pytest.mark.parametrize('code', [errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH,
                                 errno.EHOSTDOWN, errno.ENETDOWN])
def test_exception_chain_retains_proven_connection_outage(code):
    assert classify_persistence_error(_wrapped(OSError(code, 'socket'))) == 'unreachable'


@pytest.mark.parametrize('exc,cause', [
    (DiskFull('full'), 'disk'), (CorruptStoreError('damage'), 'corrupt'),
    (StoreContention('held'), 'locked'), (sqlite3.OperationalError('database locked'), 'locked'),
    (OSError(errno.ENOSPC, 'full'), 'disk'),
    (TimeoutError('timed out'), 'unknown'), (StoreUnavailable('connection refused'), 'store_unavailable'),
    (StoreUnavailable('not initialized'), 'store_unavailable'), ('connection refused', 'unknown'),
])
def test_non_network_causes_never_get_a_resume_allowance(exc, cause):
    assert classify_persistence_error(exc) == cause


def test_disk_failure_wins_over_stale_network_context_and_cycles_terminate():
    exc = _wrapped(OSError(errno.ECONNREFUSED, 'socket'))
    exc.__context__ = DiskFull('full')
    exc.__suppress_context__ = False
    assert classify_persistence_error(exc) != 'unreachable'
    loop = StoreUnavailable('opaque')
    loop.__cause__ = loop
    assert classify_persistence_error(loop) == 'store_unavailable'


def test_store_timeout_has_distinct_cause_without_replay_allowance():
    error = StoreUnavailable('POST /v1/sessions/s1/messages failed: timed out')
    assert classify_persistence_error(error) == 'store_unavailable'
    assert not is_backend_unreachable(error)
    assert classify_persistence_error(_wrapped(TimeoutError('timed out'))) == 'store_unavailable'
    assert not is_backend_unreachable(_wrapped(TimeoutError('timed out')))


@pytest.mark.parametrize('error', [
    AuthorityRefusal('storage_unavailable'),
    'RPC error: AuthorityRefusal: storage_unavailable',
    ControlPlaneError('409 storage_unavailable'),
])
def test_authority_storage_unavailable_is_not_local_disk_or_connection_outage(error):
    assert classify_persistence_error(error) == 'store_unavailable'
    assert not is_backend_unreachable(error)


def test_authority_storage_cause_survives_message_wrapping_and_stale_network_context():
    error = AuthorityRefusal('storage_unavailable')
    assert not isinstance(error, STORE_FAILURES)
    error.args = ('opaque authority refusal',)
    error.__cause__ = OSError(errno.ECONNREFUSED, 'socket')
    assert classify_persistence_error(error) == 'store_unavailable'
    assert not is_backend_unreachable(error)


@pytest.mark.parametrize('reason', ['owner_mismatch', 'ownership_conflict'])
def test_owner_refusal_is_not_storage_unavailability_or_a_lost_turn_lease(reason):
    # Ownership covers routing/runtime scope too; the turn-lease copy would assert a takeover.
    assert classify_persistence_error(AuthorityRefusal(reason)) == 'unknown'
