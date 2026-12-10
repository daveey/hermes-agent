"""Revision-pinned bounded graph reads and original-row keyed mutation plans.

Only the atomic delta is capped. Retained tables can exceed a legacy snapshot
cap. A changed clock discards every page; uncertain publication never replays.
"""
from __future__ import annotations

import copy
import json
import time

from hermes_cli.control_plane import ControlPlaneError

from ...core.errors import AuthorityRefusal, PermanentStoreError, StoreUnavailable, TransientStoreError
from ...core.read_budget import retry_sleep
from .._worker_graph_rows import DOMAINS, TABLES, bad, snapshots


def tables(transaction):
    if transaction.path == 'profile-graph':
        from .profile_graph import EXTRA_TABLES
        return (*TABLES, *EXTRA_TABLES)
    return TABLES


def kind(transaction):
    return 'profile' if transaction.path == 'profile-graph' else 'worker'


def read(transaction):
    batch = getattr(transaction.client, 'graph_pages', None)
    if batch is not None:
        response = read_batches(transaction, batch)
        if response is not None:
            return response
    return read_legacy(transaction)


def read_page(call, deadline, *args, **body):
    """Retry only pre-read snapshot admission refusals, never graph publication.

    Keep the identical cursor/revision pin. A later revision conflict still
    discards the whole collection through the existing transaction boundary.
    """
    for delay in (0.05, 0.1, None):
        if time.monotonic() >= deadline:
            raise StoreUnavailable('Aurora paginated graph read deadline exceeded')
        try:
            return call(*args, **body)
        except TransientStoreError as exc:
            cause = exc.__cause__
            if (delay is None or not isinstance(cause, ControlPlaneError)
                    or cause.status != 503 or cause.detail != {'detail': 'snapshot_read_busy'}):
                raise
            if time.monotonic() + delay >= deadline:
                raise StoreUnavailable('Aurora paginated graph read deadline exceeded') from exc
            retry_sleep(delay)


def read_legacy(transaction):
    result = {name: {} for name in transaction.domains}
    revisions = None
    deadline = time.monotonic() + 120
    for table in tables(transaction):
        found, after = [], None
        for _ in range(10000):
            if time.monotonic() >= deadline:
                raise StoreUnavailable('Aurora paginated graph read deadline exceeded')
            try:
                page = read_page(transaction.client.call, deadline, 'worker-graph/page', graph=kind(transaction),
                    table=table.domain + '.' + table.label, after=after, expected_revisions=revisions, limit=256)
            except AuthorityRefusal as exc:
                if revisions is not None:
                    exc.graph_page_conflict = True
                raise
            if time.monotonic() >= deadline:
                raise StoreUnavailable('Aurora paginated graph read deadline exceeded')
            if page.keys() != {'revisions', 'rows', 'next'}:
                raise bad()
            current = transaction._clocks(page['revisions'])
            if revisions is not None and current != revisions:
                raise bad()
            revisions = current
            rows = page['rows']
            if not isinstance(rows, list) or len(rows) > 256:
                raise bad()
            found.extend(rows)
            cursor = page['next']
            if cursor is None:
                break
            if (not rows or type(cursor) not in (int, str) or type(cursor) is bool
                    or after is not None and (type(cursor) is not type(after) or cursor <= after)):
                raise bad()
            after = cursor
        else:
            raise StoreUnavailable('Aurora paginated graph page budget exceeded')
        result[table.domain][table.label] = found
    if transaction.path == 'worker-graph/session-observation':
        response = read_page(transaction.client.call, deadline, 'worker-graph/session-facts', expected_revisions=revisions)
        if response.keys() != {'revisions', 'observation'} or transaction._clocks(response['revisions']) != revisions:
            raise bad()
        result['observation'] = response['observation']
    return dict(revisions=revisions, **result)


def read_batches(transaction, batch):
    result = {name: {} for name in transaction.domains}
    pending = {}
    for table in tables(transaction):
        name = table.domain + '.' + table.label
        pending[name] = None
        result[table.domain][table.label] = []
    revisions = None
    deadline = time.monotonic() + 120
    for _ in range(10000):
        if time.monotonic() >= deadline:
            raise StoreUnavailable('Aurora paginated graph read deadline exceeded')
        try:
            reply = read_page(batch, deadline, graph=kind(transaction), expected_revisions=revisions,
                          tables=[dict(table=name, after=after, limit=256) for name, after in pending.items()])
        except AuthorityRefusal as exc:
            if revisions is not None:
                exc.graph_page_conflict = True
            raise
        if reply is None and revisions is None:
            return None
        if time.monotonic() >= deadline:
            raise StoreUnavailable('Aurora paginated graph read deadline exceeded')
        if not isinstance(reply, dict) or reply.keys() != {'revisions', 'pages'}:
            raise bad()
        current = transaction._clocks(reply['revisions'])
        if revisions is not None and current != revisions:
            raise bad()
        revisions = current
        pages = reply['pages']
        if not isinstance(pages, dict) or not pages or not pages.keys() <= pending.keys():
            raise bad()
        for name, page in pages.items():
            if not isinstance(page, dict) or page.keys() != {'rows', 'next'}:
                raise bad()
            rows, cursor = page['rows'], page['next']
            if not isinstance(rows, list) or len(rows) > 256:
                raise bad()
            after = pending[name]
            if cursor is not None and (not rows or type(cursor) not in (int, str)
                    or after is not None and (type(cursor) is not type(after) or cursor <= after)):
                raise bad()
            domain, label = name.split('.')
            result[domain][label].extend(rows)
            if cursor is None:
                del pending[name]
            else:
                pending[name] = cursor
        if not pending:
            if transaction.path == 'worker-graph/session-observation':
                response = read_page(transaction.client.call, deadline, 'worker-graph/session-facts', expected_revisions=revisions)
                if response.keys() != {'revisions', 'observation'} or transaction._clocks(response['revisions']) != revisions:
                    raise bad()
                result['observation'] = response['observation']
            return dict(revisions=revisions, **result)
    raise StoreUnavailable('Aurora paginated graph page budget exceeded')


def changes(transaction, before, after):
    # Validate every retained row and cross-table invariant without imposing the
    # old aggregate write cap. Bound the mutation, not historical population.
    snapshots({name: after[name] for name in DOMAINS}, bounded=False)
    from .transaction import _constraints
    _constraints(after)
    if transaction.path == 'profile-graph':
        from .profile_graph import _extra
        _extra(after, bounded=False)
    result = []
    count = 0
    for table in tables(transaction):
        old_rows, new_rows = before[table.domain][table.label], after[table.domain][table.label]
        key = lambda row: tuple(row[name] for name in table.keys)
        old, new = {key(row): row for row in old_rows}, {key(row): row for row in new_rows}
        moves = []
        if table.domain != 'ledger':
            # Keep the longest desired prefix already in relative source order.
            # Move only the remaining suffix to the end, without deleting rows
            # that may have FK children. New keys can occupy former key slots.
            positions = {key(row): i for i, row in enumerate(old_rows)}
            previous = -1
            tail = False
            natural = [k for k in old if k in new] + [k for k in new if k not in old]
            if natural != list(new):
                for row in new_rows:
                    position = positions.get(key(row), -1)
                    tail = tail or position <= previous
                    if tail:
                        moves.append({name: row[name] for name in table.keys})
                    else:
                        previous = position
        deleted = [{name: row[name] for name in table.keys} for k, row in old.items() if k not in new]
        puts = [row for k, row in new.items() if k not in old or row != old[k]]
        count += len(deleted) + len(puts) + len(moves)
        if deleted or puts or moves:
            change = dict(table=table.domain + '.' + table.label, deletes=deleted, puts=copy.deepcopy(puts))
            if moves:
                change['moves'] = moves
            result.append(change)
    if count > 10000 or len(json.dumps(result, ensure_ascii=True).encode()) > 8 * 1024 * 1024 - 4096:
        raise PermanentStoreError('Aurora graph delta exceeds bounded mutation budget')
    return result
