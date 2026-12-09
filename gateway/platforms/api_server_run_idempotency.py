"""Aurora-backed, physical-home-scoped idempotency reservations for API runs."""
from __future__ import annotations

import hmac
import time
import uuid
from pathlib import Path
from typing import Any

from gateway.hosted_room_peer import MAX_STATUS_GRANT_TTL_SECONDS
from persistence_assembly import open_coordination_document
from persistence.core.errors import AuthorityRefusal

TERMINAL_STATUSES = frozenset({'completed', 'failed', 'cancelled', 'interrupted'})
_CLOSED_FINGERPRINT = 'closed'


def _record(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ('run_id', 'status', 'owner_pid', 'owner_started', 'updated_at')}


def _outcome(row: dict[str, Any], fingerprint: str):
    return ('reused' if hmac.compare_digest(row['fingerprint'], fingerprint) else 'conflict'), _record(row)


class RunIdempotencyStore:
    """One CP document CAS includes prune, lookup, retention and reservation.

    ``db_path`` is retained only as an owning-home hint; no database is opened.
    Tests may inject a document implementing the same pure-reducer contract.
    """
    RETENTION_SECONDS = 24 * 60 * 60
    ACKNOWLEDGED_RETENTION_SECONDS = 24 * 60 * 60

    def __init__(self, db_path: str | None = None, *, document=None):
        from hermes_constants import get_hermes_home
        if db_path == ':memory:' and document is None:
            raise ValueError('Run idempotency requires durable Aurora storage')
        home = Path(db_path).parent if db_path else get_hermes_home()
        self._document = document if document is not None else open_coordination_document(
            home, 'api.runs.v1', {'rows': []}, legacy_source=Path(db_path) if db_path else home / 'runs_idempotency.db')

    @property
    def durable(self) -> bool:
        return True

    def _prune(self, state, now):
        def expired(row):
            ack = row.get('acknowledged_at')
            horizon = row['retention_until']
            stale = (ack is not None and ack <= now - self.ACKNOWLEDGED_RETENTION_SECONDS
                     or horizon > 0 and horizon <= now
                     or horizon <= 0 and row['updated_at'] < now - self.RETENTION_SECONDS)
            return stale and row['status'].get('status') in TERMINAL_STATUSES
        state['rows'] = [row for row in state['rows'] if not expired(row)]

    def reserve(self, scope: str, key: str, fingerprint: str, run_id: str, status: dict[str, Any], *,
                owner_pid: int = 0, owner_started: int = 0, retention_until: float = 0):
        now = time.time()
        until = max(0.0, float(retention_until or 0))
        def reduce(state):
            self._prune(state, now)
            for row in state['rows']:
                if (row['scope'], row['key']) == (scope, key):
                    if row['fingerprint'] == fingerprint:
                        row['retention_until'] = max(row['retention_until'], until)
                    return _outcome(row, fingerprint)
            if any(row['run_id'] == run_id for row in state['rows']):
                raise AuthorityRefusal('admission_conflict')
            row = dict(scope=scope, key=key, fingerprint=fingerprint, run_id=run_id, status=status,
                       owner_pid=int(owner_pid or 0), owner_started=int(owner_started or 0),
                       retention_until=until, acknowledged_at=None, created_at=now, updated_at=now)
            state['rows'].append(row)
            return 'created', _record(row)
        return self._document.run(reduce)

    def lookup(self, scope: str, key: str, fingerprint: str, *, retention_until: float = 0):
        now = time.time()
        until = max(0.0, float(retention_until or 0))
        def reduce(state):
            for row in state['rows']:
                if (row['scope'], row['key'], row['fingerprint']) == (scope, key, fingerprint):
                    row['retention_until'] = max(row['retention_until'], until)
            self._prune(state, now)
            row = next((r for r in state['rows'] if (r['scope'], r['key']) == (scope, key)), None)
            return ('missing', None) if row is None else _outcome(row, fingerprint)
        return self._document.run(reduce)

    def find_or_close(self, scope: str, key: str):
        now, closed_id = time.time(), 'closed_' + uuid.uuid4().hex
        def reduce(state):
            self._prune(state, now)
            row = next((r for r in state['rows'] if (r['scope'], r['key']) == (scope, key)), None)
            if row is None:
                state['rows'].append(dict(scope=scope, key=key, fingerprint=_CLOSED_FINGERPRINT,
                    run_id=closed_id, status={'status': 'cancelled'}, owner_pid=0, owner_started=0,
                    retention_until=now + MAX_STATUS_GRANT_TTL_SECONDS, acknowledged_at=None,
                    created_at=now, updated_at=now))
            elif row['fingerprint'] != _CLOSED_FINGERPRINT:
                return 'found', _record(row)
            else:
                row['retention_until'] = max(row['retention_until'], now + MAX_STATUS_GRANT_TTL_SECONDS)
            return 'closed', None
        return self._document.run(reduce)

    def status_for_run(self, scope: str, run_id: str, *, retention_until: float = 0):
        until = max(0.0, float(retention_until or 0))
        def reduce(state):
            row = next((r for r in state['rows'] if (r['scope'], r['run_id']) == (scope, run_id)), None)
            if row is None:
                return None
            row['retention_until'] = max(row['retention_until'], until)
            return {k: v for k, v in _record(row).items() if k != 'run_id'}
        return self._document.run(reduce)

    def extend_retention(self, scope: str, run_id: str, until: float) -> bool:
        checked = max(0.0, float(until or 0))
        if not checked:
            return False
        def reduce(state):
            for row in state['rows']:
                if (row['scope'], row['run_id']) == (scope, run_id):
                    row['retention_until'] = max(row['retention_until'], checked)
                    return True
            return False
        return self._document.run(reduce)

    def owns_run(self, scope: str, run_id: str) -> bool:
        return self._document.run(lambda s: any((r['scope'], r['run_id']) == (scope, run_id)
                                               for r in s['rows']), write=False)

    def update_status(self, run_id: str, status: dict[str, Any]) -> None:
        now = time.time()
        def reduce(state):
            for row in state['rows']:
                if row['run_id'] == run_id:
                    row.update(status=status, updated_at=now)
        self._document.run(reduce)

    def forget(self, scope: str, key: str) -> None:
        def reduce(state):
            state['rows'] = [r for r in state['rows'] if (r['scope'], r['key']) != (scope, key)]
        self._document.run(reduce)

    def close(self) -> None:
        self._document.close()
