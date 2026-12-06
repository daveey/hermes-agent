"""Pure typed hosted cuts; explicit injection until ALL public callers are ported.

No local file adapter, SQL ingress, sqlite3, provisioning or error fallback.
The shared source of an import is immutable and its original clock is fenced
by the CP in the SAME transaction as destination authority/hosted publication.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, TypeVar

from ...core.errors import AuthorityRefusal, PermanentStoreError
from .._worker_graph_rows import bad, revision
from . import hosted_schema
from .profile_graph import PROFILE_DOMAINS, ProfileSnapshot
from .transaction import GraphTransaction, detached, proven_conflict

HOSTED_DOMAINS = (*PROFILE_DOMAINS, 'hosted')
T = TypeVar('T')


def canonical_home(value: str) -> None:
    path = PurePosixPath(value)
    if not value.startswith('/') or value.startswith('//') or '..' in path.parts or str(path) != value:
        raise PermanentStoreError('Hosted coordination requires canonical absolute profile_home')


@dataclass
class HostedSnapshot(ProfileSnapshot):
    hosted: dict[str, Any]

    @classmethod
    def decode(cls, value: Any) -> HostedSnapshot:
        if not isinstance(value, dict) or value.keys() != set(HOSTED_DOMAINS):
            raise bad()
        base = ProfileSnapshot.decode({key: value[key] for key in PROFILE_DOMAINS})
        hosted_schema.validate(value['hosted'], bounded=False, placement='profile')
        return cls(**vars(base), hosted=copy.deepcopy(value['hosted']))

    def wire(self) -> dict[str, Any]:
        hosted_schema.validate(self.hosted, bounded=True, placement='profile')
        return {**super().wire(), 'hosted': copy.deepcopy(self.hosted)}


class HostedGraphTransaction(GraphTransaction[HostedSnapshot]):
    path = 'hosted-graph'
    domains = HOSTED_DOMAINS
    snapshot_type = HostedSnapshot

    def __init__(self, client: Any, *, read_only: bool, preserve_epoch: bool = False) -> None:
        canonical_home(client.owner.profile_home)
        super().__init__(client, read_only=read_only, preserve_epoch=preserve_epoch)

    def _clocks(self, value: Any) -> dict[str, int]:
        if not isinstance(value, dict) or value.keys() != set(HOSTED_DOMAINS):
            raise bad()
        return {key: revision(value[key]) for key in HOSTED_DOMAINS}


@dataclass
class PlacementSnapshot:
    hosted: dict[str, Any]


class HostedPlacementTransaction(GraphTransaction):
    """One independent physical placement, with exactly its own original clock."""

    def __init__(self, client: Any, *, placement: str, read_only: bool) -> None:
        canonical_home(client.owner.profile_home)
        if placement not in ('profile', 'shared'):
            raise ValueError('unknown hosted placement')
        super().__init__(client, read_only=read_only)
        self.placement = placement

    def run_prepared(self, prepare: Callable, *, write: bool) -> Any:
        with self._lock:
            self.ensure_open(write=write)
            for attempt in range(4):
                response = self.client.call('hosted/read', placement=self.placement)
                if response.keys() != {'revision', 'snapshot'}:
                    raise bad()
                clock = revision(response['revision'])
                hosted_schema.validate(response['snapshot'], bounded=False, placement=self.placement)
                if write and clock == 2**63-1:
                    raise bad()
                current = PlacementSnapshot(copy.deepcopy(response['snapshot']))
                reducer = prepare(copy.deepcopy(current))
                self.ensure_open(write=write)
                result = reducer(current)
                detached(result)
                self.ensure_open(write=write)
                if not write:
                    return copy.deepcopy(result)
                hosted_schema.validate(current.hosted, bounded=True, placement=self.placement)
                try:
                    ack = self.client.call('hosted/replace', placement=self.placement,
                                           expected_revision=clock, snapshot=copy.deepcopy(current.hosted))
                except AuthorityRefusal as exc:
                    if attempt == 3 or not proven_conflict(exc):
                        raise
                    continue
                if ack.keys() != {'revision'} or revision(ack['revision']) != clock+1:
                    raise bad()
                return copy.deepcopy(result)
            raise AssertionError('unreachable bounded hosted transition')


@dataclass
class TransferSnapshot(HostedSnapshot):
    shared: dict[str, Any]


class HostedTransferTransaction(HostedGraphTransaction):
    """One typed profile destination + immutable same-install shared source."""

    def run_prepared(self, prepare: Callable, *, write: bool) -> Any:
        with self._lock:
            self.ensure_open(write=write)
            for attempt in range(4):
                response = self.client.call('hosted-transfer/read')
                if response.keys() != {'revisions', 'shared_revision', 'shared', *HOSTED_DOMAINS}:
                    raise bad()
                clocks = self._clocks(response['revisions'])
                source_clock = revision(response['shared_revision'])
                base = HostedSnapshot.decode({key: response[key] for key in HOSTED_DOMAINS})
                hosted_schema.validate(response['shared'], bounded=False, placement='shared')
                source = copy.deepcopy(response['shared'])
                current = TransferSnapshot(**vars(base), shared=copy.deepcopy(source))
                if write and max(clocks.values()) == 2**63-1:
                    raise bad()
                epochs = copy.deepcopy(current.authority['epochs'])
                reducer = prepare(copy.deepcopy(current))
                self.ensure_open(write=write)
                result = reducer(current)
                if self.preserve_epoch and current.authority['epochs'] != epochs:
                    raise AuthorityRefusal('stale_epoch', field='runtime_epoch')
                detached(result)
                self.ensure_open(write=write)
                if current.shared != source:
                    raise PermanentStoreError('Hosted transfer source is immutable')
                if not write:
                    return copy.deepcopy(result)
                proposed = current.wire()
                try:
                    ack = self.client.call('hosted-transfer/replace', expected_revisions=clocks,
                                           expected_shared_revision=source_clock, **proposed)
                except AuthorityRefusal as exc:
                    if attempt == 3 or not proven_conflict(exc):
                        raise
                    continue
                if (ack.keys() != {'revisions', 'shared_revision'}
                        or revision(ack['shared_revision']) != source_clock
                        or self._clocks(ack['revisions']) != {key: value+1 for key, value in clocks.items()}):
                    raise bad()
                return copy.deepcopy(result)
            raise AssertionError('unreachable bounded hosted transfer')
