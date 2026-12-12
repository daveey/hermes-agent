"""Complete routing-only observation; never a projected graph replacement."""
from __future__ import annotations

import json
import time

from ...core.errors import AuthorityRefusal, StoreUnavailable
from .._worker_graph_rows import TABLES, bad, rows
from .graph_pages import read_page
from .transaction import CONFLICT_ATTEMPTS, retry_conflict


_TABLE = next(table for table in TABLES if (table.domain, table.label) == ('authority', 'routing'))


def load(transaction, scope):
    with transaction._lock:
        transaction.ensure_open()
        deadline = time.monotonic() + 120
        for attempt in range(CONFLICT_ATTEMPTS):
            revisions, after, count, size = None, None, 0, 0
            result, seen = {}, set()
            try:
                while True:
                    if time.monotonic() >= deadline:
                        raise StoreUnavailable('Aurora routing read deadline exceeded')
                    reply = read_page(transaction.client.call, deadline, 'worker-graph/pages', graph='worker',
                        tables=[dict(table='authority.routing', after=after, limit=256)],
                        expected_revisions=revisions)
                    if (reply.keys() != {'revisions', 'pages'} or not isinstance(reply['pages'], dict)
                            or reply['pages'].keys() != {'authority.routing'}):
                        raise bad()
                    page = reply['pages']['authority.routing']
                    if not isinstance(page, dict) or page.keys() != {'rows', 'next'}:
                        raise bad()
                    from .._worker_graph_rows import clocks
                    current = clocks(reply['revisions'])
                    if revisions is not None and revisions != current:
                        raise bad()
                    revisions = current
                    found = rows(page['rows'], _TABLE)
                    if len(found) > 256:
                        raise bad()
                    count += len(found)
                    size += len(json.dumps(found, ensure_ascii=True).encode())
                    if count > 10000 or size > 16 * 1024 * 1024:
                        raise StoreUnavailable('Aurora routing read exceeds bounded observation budget')
                    for row in found:
                        key = (row['scope'], row['session_key'])
                        if key in seen:
                            raise bad()
                        seen.add(key)
                        if row['scope'] == scope:
                            result[row['session_key']] = row['entry_json']
                    cursor = page['next']
                    if cursor is None:
                        if time.monotonic() >= deadline:
                            raise StoreUnavailable('Aurora routing read deadline exceeded')
                        return result
                    if not found or type(cursor) is not int or after is not None and cursor <= after:
                        raise bad()
                    after = cursor
            except AuthorityRefusal as exc:
                if revisions is not None and retry_conflict(exc, attempt):
                    continue
                raise
        raise bad()
