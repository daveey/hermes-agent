"""Complete single-domain CAS, never a projected whole-graph replacement.

Reuse the original paired-ledger and gateway-state endpoints and clocks. The
parent supplies handle lifetime/read-only enforcement, not missing domain data.
"""
from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

from ...core.errors import AuthorityRefusal, StoreUnavailable, TransientStoreError
from .._worker_graph_rows import TABLES, bad, revision, rows
from .profile_graph import EXTRA_TABLES
from .transaction import CONFLICT_ATTEMPTS, detached, retry_conflict

_PATHS = {'ledger': 'delegations', 'gateway': 'gateway-state'}


class DomainTransaction:
    def __init__(self, parent, domain: str) -> None:
        if domain not in _PATHS:
            raise ValueError('unsupported independent coordination domain')
        self.parent, self.domain = parent, domain
        self.tables = tuple(t for t in (*TABLES, *EXTRA_TABLES) if t.domain == domain)

    def ensure_open(self, *, write: bool = False) -> None:
        self.parent.ensure_open(write=write)

    def _validate(self, value, *, bounded: bool) -> None:
        if not isinstance(value, dict) or value.keys() != {t.label for t in self.tables}:
            raise bad()
        for table in self.tables:
            if table.label == 'delegations':
                # The existing endpoint carries additive recovery provenance.
                # Preserve omission on legacy/new rows and exact values on reads;
                # the server preserves omitted provenance for retained IDs.
                if not isinstance(value[table.label], list):
                    raise bad()
                for row in value[table.label]:
                    if not isinstance(row, dict):
                        raise bad()
                    columns = table.columns
                    if 'recovered_admission_id' in row:
                        columns = {**columns, 'recovered_admission_id': 's?'}
                    rows([row], replace(table, columns=columns), bounded=bounded)
                # Validate duplicate identity and aggregate row bound as well.
                rows([{k: v for k, v in row.items() if k != 'recovered_admission_id'}
                      for row in value[table.label]], table, bounded=bounded)
            else:
                rows(value[table.label], table, bounded=bounded)

    def run(self, reducer, *, write: bool):
        with self.parent._lock:
            self.ensure_open(write=write)
            for attempt in range(CONFLICT_ATTEMPTS):
                try:
                    response = self.parent.client.call(_PATHS[self.domain] + '/read')
                except (StoreUnavailable, TransientStoreError, TimeoutError) as exc:
                    exc.coordination_retry_safe = True
                    raise
                except AuthorityRefusal as exc:
                    if exc.reason in {'storage_unavailable', 'revision_conflict'}:
                        exc.coordination_retry_safe = True
                    raise
                if not isinstance(response, dict) or response.keys() != {'revision', *(t.label for t in self.tables)}:
                    raise bad()
                clock = revision(response['revision'])
                value = {t.label: response[t.label] for t in self.tables}
                self._validate(value, bounded=False)
                if write and clock == 2**63 - 1:
                    raise bad()
                current = SimpleNamespace(**{self.domain: copy.deepcopy(value)})
                result = reducer(current)
                detached(result)
                self.ensure_open(write=write)
                if not write:
                    return copy.deepcopy(result)
                proposed = getattr(current, self.domain)
                self._validate(proposed, bounded=True)
                try:
                    ack = self.parent.client.call(_PATHS[self.domain] + '/replace',
                        expected_revision=clock, **copy.deepcopy(proposed))
                except AuthorityRefusal as exc:
                    if not retry_conflict(exc, attempt):
                        raise
                    continue
                if not isinstance(ack, dict) or ack.keys() != {'revision'} or revision(ack['revision']) != clock + 1:
                    raise bad()
                return copy.deepcopy(result)
            raise AssertionError('unreachable bounded coordination transition')
