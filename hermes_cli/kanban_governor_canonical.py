"""Read-only canonical task cuts for governor observations, never dispatch authority.

All HTTP completes before opening a source transaction. A complete snapshot is
pinned to one authenticated Board incarnation/head; a moving cut is unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

MAX_PAGES = 100
MAX_TASKS = 100000
STATUSES = frozenset(('done', 'archived', 'running', 'review', 'todo', 'ready', 'scheduled', 'blocked', 'triage'))


@dataclass(frozen=True)
class CanonicalTasks:
    gateway: str
    board: str
    incarnation: str
    principal: str
    head: int
    # Only the fields the pure row rules consume; versions cover intervening ABA.
    rows: tuple


def task_tuple(row, *, canonical=False):
    tid = row['uid'] if canonical else row['id']
    version = row['version'] if canonical else row['sync_version']
    status, assignee = row['status'], row['assignee']
    if (not isinstance(tid, str) or not tid or status not in STATUSES or
            type(version) is not int or version < 0 or
            assignee is not None and not isinstance(assignee, str)):
        raise ValueError('incomplete or unrecognized canonical task')
    if canonical and row.get('id') != tid:
        raise ValueError('canonical task identity mismatch')
    return tid, status, version, assignee


def _capability(hub, board):
    cap = hub._call('GET', f'/v2/boards/{quote(board, safe="")}/replay/capability')
    if (not isinstance(cap, dict) or not isinstance(cap.get('board_incarnation'), str) or
            not cap['board_incarnation'] or not isinstance(cap.get('gateway_principal'), str) or
            not cap['gateway_principal']):
        raise ValueError('authenticated canonical board incarnation unavailable')
    return cap['board_incarnation'], cap['gateway_principal']


def read(hub, board: str) -> CanonicalTasks:
    """Supported authenticated exhaustive task snapshot; no SQLite handle needed."""
    identity = _capability(hub, board)
    after, head, rows = '', None, {}
    for _ in range(MAX_PAGES):
        page = hub.snapshot_page(board, 'tasks', after=after)
        if (not isinstance(page, dict) or page.get('table') != 'tasks' or
                type(page.get('head')) is not int or page['head'] < 0 or
                type(page.get('more')) is not bool or not isinstance(page.get('rows'), list)):
            raise ValueError('incomplete canonical task page')
        head = page['head'] if head is None else head
        if page['head'] != head:
            raise ValueError('moving canonical task cut')
        last_cursor = after
        for row in page['rows']:
            if not isinstance(row, dict):
                raise ValueError('malformed canonical task row')
            cursor = row.get('id')
            if not isinstance(cursor, str) or cursor <= last_cursor:
                raise ValueError('duplicate or unordered canonical task page')
            last_cursor = cursor
            # Include tombstones in pagination custody even though not in census.
            if row.get('deleted_at') is not None:
                continue
            item = task_tuple(row, canonical=True)
            if item[0] in rows:
                raise ValueError('duplicate canonical task')
            rows[item[0]] = item
            if len(rows) > MAX_TASKS:
                raise ValueError('canonical task census bound exceeded')
        if not page['more']:
            break
        next_after = page.get('next')
        if not page['rows'] or not isinstance(next_after, str) or next_after != last_cursor or next_after <= after:
            raise ValueError('canonical task page did not advance')
        after = next_after
    else:
        raise ValueError('canonical task census incomplete')
    tail = hub.changes(board, head, limit=1)
    if (not isinstance(tail, dict) or tail.get('head') != head or tail.get('next') != head or
            tail.get('more') is not False or tail.get('changes') != []):
        raise ValueError('canonical revision mismatch')
    if _capability(hub, board) != identity:
        raise ValueError('canonical board incarnation changed')
    return CanonicalTasks(hub.ident.gateway, board, identity[0], identity[1], head, tuple(sorted(rows.values())))
