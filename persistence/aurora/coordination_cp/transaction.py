"""Owner-scoped CP snapshots: no SQL evaluation, local store or HTTP replay.

Reducers receive detached row data. They must have no external effects: only a
proven revision conflict may recompute them. Unknown write outcomes escape.
"""
from __future__ import annotations

import copy
import random
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar, cast

from hermes_cli.control_plane import ControlPlaneError

from ...core.context import ProfileScope
from ...core.errors import (
    AuthorityRefusal,
    FenceStale,
    PermanentStoreError,
    StaleFenceKind,
    StoreUnavailable,
    TransientStoreError,
)
from .._transport import AuroraTransport
from .._worker_graph_rows import DOMAINS, bad, clocks, snapshots

T = TypeVar('T')
CONFLICT_ATTEMPTS = 16


def fence_remote_epoch(transaction: Any, remote_ctx: Any, epoch: int, *, write: bool = True) -> bool:
    if remote_ctx is None or remote_ctx.coordination_owner is not None:
        return False
    if type(epoch) is not int or epoch < 1:
        raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')
    transaction.ensure_open(write=write)
    if write:
        remote_ctx.require_writable()
    out = remote_ctx.transport.request(
        'GET',
        '/v1/runtime/epochs/latest',
        query={'profile_name': remote_ctx.profile, **remote_ctx.runtime_fields()},
        entity='runtime_epoch',
    )
    current = (out or {}).get('epoch')
    if type(current) is not int or current != epoch:
        raise FenceStale(StaleFenceKind.STALE_EPOCH, 'runtime_epoch', 'singleton')
    return True


@dataclass(frozen=True)
class Owner:
    install_id: str
    profile_home: str

    def __post_init__(self) -> None:
        if not isinstance(self.install_id, str) or re.fullmatch('[0-9a-f]{32}', self.install_id) is None:
            raise StoreUnavailable('Aurora coordination requires an existing physical install identity')
        if not isinstance(self.profile_home, str) or not self.profile_home or '\x00' in self.profile_home:
            raise StoreUnavailable('Aurora coordination requires a canonical profile home')
        if not Path(self.profile_home).is_absolute():
            raise StoreUnavailable('Aurora coordination requires a canonical profile home')

    @classmethod
    def existing(cls, root: Path, scope: ProfileScope) -> Owner:
        # Do not use get_install_id/read_or_create_install_id: malformed or
        # missing ownership is a refusal, never authorization to mint or clone.
        try:
            value = (root / 'install_id').read_text(encoding='utf-8').removesuffix('\n')  # windows-footgun: ok -- owner identity is literal; a BOM must be refused, not stripped
        except (OSError, UnicodeError) as exc:
            raise StoreUnavailable('Aurora coordination install identity is unavailable') from exc
        return cls(value, str(scope.profile_dir))

    def wire(self) -> dict[str, str]:
        return {'install_id': self.install_id, 'profile_home': self.profile_home}


@dataclass
class GraphSnapshot:
    metadata: dict[str, Any]
    authority: dict[str, Any]
    ledger: dict[str, Any]
    workers: dict[str, Any]

    @classmethod
    def decode(cls, value: Any) -> GraphSnapshot:
        valid = snapshots(value, bounded=False)
        _constraints(valid)
        return cls(**copy.deepcopy(valid))

    def wire(self) -> dict[str, Any]:
        value = {domain: getattr(self, domain) for domain in DOMAINS}
        snapshots(value)
        _constraints(value)
        return copy.deepcopy(value)


def _constraints(value: dict[str, Any]) -> None:
    # These were SQLite CHECKs in the former callback evaluator. Enforce before
    # invoking any reducer and again before publishing its proposed mutation.
    for row in value['authority']['epochs']:
        if row['singleton'] != 1 or row['epoch'] <= 0:
            raise bad()
    for row in value['workers']['executions']:
        if (row['kind'] not in ('cron', 'child', 'compute', 'kanban')
                or row['status'] not in ('registered', 'running', 'unknown', 'terminal')
                or row['last_sequence'] < 0):
            raise bad()
    if any(row['sequence'] <= 0 for row in value['workers']['receipts']):
        raise bad()


def proven_conflict(exc: AuthorityRefusal) -> bool:
    cause = exc.__cause__
    return (exc.reason == 'revision_conflict' and isinstance(cause, ControlPlaneError)
            and cause.status == 409)


def retry_conflict(exc: AuthorityRefusal, attempt: int) -> bool:
    """Yield to shared-owner writers only after a definitive CAS rollback.

    All slots share authority clocks. Four immediate attempts can exhaust before
    a busy peer finishes; bounded equal jitter breaks synchronized retry waves.
    Unknown publication outcomes and storage/ownership refusals never replay.
    """
    if not proven_conflict(exc) or attempt >= CONFLICT_ATTEMPTS - 1:
        return False
    ceiling = 0.025 * 2 ** min(attempt, 5)
    time.sleep(random.uniform(ceiling / 2, ceiling))
    return True


def detached(value: Any) -> None:
    """Refuse lazy/connection-dependent results before any HTTP publication."""
    if is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            detached(getattr(value, field.name))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            detached(key)
            detached(item)
    elif isinstance(value, (tuple, list, set, frozenset)):
        for item in value:
            detached(item)
    elif not isinstance(value, (str, int, float, bool, type(None))):
        raise PermanentStoreError('Aurora coordination reducer returned an unsupported result')


class CoordinationClient:
    """One immutable physical owner; transport supplies authentication/errors."""

    def __init__(self, transport: AuroraTransport, owner: Owner, *, receipts=None) -> None:
        self.transport = transport
        self.owner = owner
        self.receipts = receipts

    def graph_pages(self, **body: Any) -> dict[str, Any] | None:
        """Expand-first rollout: only a definitive absent route permits legacy reads."""
        try:
            return self.call('worker-graph/pages', **body)
        except StoreUnavailable as exc:
            cause = exc.__cause__
            if isinstance(cause, ControlPlaneError) and cause.status == 404:
                return None
            raise

    def call(self, path: str, **body: Any) -> dict[str, Any]:
        if self.receipts is not None:
            body = self.receipts.request(path, body)
        response = self.transport.request(
            'POST', '/v1/coordination/' + path, body={**body, **self.owner.wire()},
            missing=lambda: StoreUnavailable('Aurora coordination API is not provisioned'),
        )
        if not isinstance(response, dict):
            raise bad()
        return response if self.receipts is None else self.receipts.response(path, response)


S = TypeVar('S', bound=GraphSnapshot)


class GraphTransaction(Generic[S]):
    """Pure reducers over the existing four-clock atomic worker graph primitive."""

    path = 'worker-graph'
    domains: tuple[str, ...] = DOMAINS
    snapshot_type: type[GraphSnapshot] = GraphSnapshot

    def _clocks(self, value: Any) -> dict[str, int]:
        return clocks(value)

    def __init__(self, client: CoordinationClient, *, read_only: bool, preserve_epoch: bool = False, paginated: bool = False) -> None:
        self.client = client
        self.read_only = read_only
        self.preserve_epoch = preserve_epoch
        self.paginated = paginated
        self._closed = False
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def ensure_open(self, *, write: bool = False) -> None:
        if self._closed:
            raise StoreUnavailable('Aurora coordination handle is closed')
        if write and self.read_only:
            raise PermanentStoreError('aurora store handle is read-only')

    def run(self, reducer: Callable[[S], T], *, write: bool) -> T:
        return self.run_prepared(lambda snapshot: reducer, write=write)

    def run_prepared(self, prepare: Callable[[S], Callable[[S], T]], *, write: bool) -> T:
        """Observe host facts per attempt, then apply a side-effect-free reducer.

        Preparation sees a detached read cut. It may observe process/owner memory,
        but never writes a remote resource. Only proven CAS conflict repeats it;
        unknown HTTP outcomes still propagate without replay.
        """
        with self._lock:
            self.ensure_open(write=write)
            for attempt in range(CONFLICT_ATTEMPTS):
                try:
                    if self.paginated:
                        from .graph_pages import read
                        response = read(self)
                    else:
                        response = self.client.call(self.path + '/read')
                except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
                    exc.coordination_retry_safe = True
                    raise
                except AuthorityRefusal as exc:
                    if self.paginated and getattr(exc, 'graph_page_conflict', False) and retry_conflict(exc, attempt):
                        continue
                    if exc.reason in {'storage_unavailable', 'revision_conflict'}:
                        exc.coordination_retry_safe = True
                    raise
                if response.keys() != {'revisions', *self.domains}:
                    raise bad()
                revisions = self._clocks(response['revisions'])
                current = cast(S, self.snapshot_type.decode({domain: response[domain] for domain in self.domains}))
                if write and max(revisions.values()) == 2**63 - 1:
                    raise bad()
                before = {domain: copy.deepcopy(getattr(current, domain)) for domain in self.domains} if self.paginated else None
                epochs = copy.deepcopy(current.authority['epochs'])
                reducer = prepare(copy.deepcopy(current))
                self.ensure_open(write=write)
                result = reducer(current)
                if self.preserve_epoch and current.authority['epochs'] != epochs:
                    raise AuthorityRefusal('stale_epoch', field='runtime_epoch')
                detached(result)
                self.ensure_open(write=write)
                if not write:
                    return copy.deepcopy(result)
                if self.paginated:
                    from .graph_pages import changes, kind
                    after = {domain: getattr(current, domain) for domain in self.domains}
                    proposed = dict(graph=kind(self), changes=changes(self, before, after))
                    if self.path == 'worker-graph/session-observation':
                        proposed['observation'] = after['observation']
                    path = 'worker-graph/patch'
                else:
                    proposed = current.wire()
                    path = self.path + '/replace'
                try:
                    ack = self.client.call(path, expected_revisions=revisions, **proposed)
                except AuthorityRefusal as exc:
                    if not retry_conflict(exc, attempt):
                        raise
                    continue
                if ack.keys() != {'revisions'}:
                    raise bad()
                if self._clocks(ack['revisions']) != {domain: old + 1 for domain, old in revisions.items()}:
                    raise bad()
                return copy.deepcopy(result)
            raise AssertionError('unreachable bounded coordination transition')
