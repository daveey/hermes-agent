"""Bounded typed close cleanup; each page is an atomic original-clock command.

A sweep is not one transaction. Unknown outcomes (including malformed ACKs)
escape without retry evidence; startup must not replay already committed pages.
"""
from __future__ import annotations

from .._worker_graph_rows import bad, clocks
from .transaction import CoordinationClient

PAGE_SIZE = 64
MAX_SCANNED = 10000
MAX_KEY_BYTES = 65536
PATH = 'worker-graph/session-observation/forget-finished'


def forget_finished(client: CoordinationClient, epoch: int) -> int:
    after = None
    scanned = deleted = 0
    previous = None
    while scanned < MAX_SCANNED:
        limit = min(PAGE_SIZE, MAX_SCANNED - scanned)
        reply = client.call(PATH, epoch=epoch, limit=limit, after=after)
        if reply.keys() != {'deleted', 'scanned', 'next_cursor', 'revisions'}:
            raise bad()
        count, removed = reply['scanned'], reply['deleted']
        if type(count) is not int or type(removed) is not int or not 0 <= removed <= count <= limit:
            raise bad()
        revisions = clocks(reply['revisions'])
        if any(value == 0 for value in revisions.values()):
            raise bad()
        if previous is not None and any(revisions[key] <= previous[key] for key in revisions):
            raise bad()
        cursor = reply['next_cursor']
        if cursor is not None:
            if not isinstance(cursor, str) or count != limit:
                raise bad()
            try:
                encoded = cursor.encode('utf-8')
            except UnicodeEncodeError as exc:
                raise bad() from exc
            if not encoded or len(encoded) > MAX_KEY_BYTES or (after is not None and encoded <= after.encode('utf-8')):
                raise bad()
        scanned += count
        deleted += removed
        if cursor is None:
            return deleted
        after, previous = cursor, revisions
    # Earlier batches may have committed. Do not return a falsely complete count
    # or advertise the failure as safe for an automatic startup retry.
    raise bad()
