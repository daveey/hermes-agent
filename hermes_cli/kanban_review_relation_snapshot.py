"""Snapshot discovery for canonical pull-only review evidence.

Older Boards have no review inventory advertisement and remain legacy-only. The
advertisement is transport support, not completeness/authentication of verdicts.
"""
from __future__ import annotations

from hermes_cli import kanban_db_sync as sync
from hermes_cli.kanban_review_relation_sync import TABLES, ReviewRelationConflict, retained


def advertised(page):
    value = page.get('review_relations_v1')
    if value is None:
        return False
    if not isinstance(value, list) or value != list(TABLES):
        raise ReviewRelationConflict('review snapshot unsupported relation inventory')
    return True


def validate(page, table, after):
    if (not isinstance(page, dict) or page.get('table') != table
            or type(page.get('head')) is not int or page['head'] < 0
            or not isinstance(page.get('rows'), list) or type(page.get('more')) is not bool):
        raise ReviewRelationConflict('review snapshot malformed page')
    if not advertised(page):
        raise ReviewRelationConflict('review snapshot missing relation inventory')
    if table not in TABLES:
        # task_events has an opaque ord-based cursor, not lexical UID order.
        return
    ids = []
    for row in page['rows']:
        if not isinstance(row, dict) or not isinstance(row.get('uid'), str) or row['uid'] <= after:
            raise ReviewRelationConflict('review snapshot invalid row identity/order')
        ids.append(row['uid'])
    if ids != sorted(set(ids)):
        raise ReviewRelationConflict('review snapshot duplicate or unordered rows')
    if page['more'] and (not ids or page.get('next') != ids[-1]):
        raise ReviewRelationConflict('review snapshot nonadvancing page')


def resync(conn, hub, board, *, observers, partition=None):
    """Legacy tables plus advertised pull-only inventory, no capture/import change."""
    from hermes_cli import kanban_sync_client as client
    from hermes_cli.kanban_sync_quarantine import certified_page
    from hermes_cli.kanban_sync_snapshot_tasks import finish_rebuild
    from hermes_cli.kanban_sync_stop import checkpoint
    from hermes_cli.kanban_review_relation_recovery import Coverage
    coverage = Coverage(conn)
    order = list(client.IMPORT_ORDER)
    head, count = None, 0
    has_reviews = None
    for table in order:
        after = ''
        while True:
            checkpoint()
            page = hub.snapshot_page(board, table, after)
            checkpoint()
            if has_reviews is None:
                has_reviews = advertised(page)
                if not has_reviews and retained(conn):
                    raise client.SyncUnavailable('review relations retained but snapshot support unavailable')
                if has_reviews:
                    order.extend(TABLES)  # distinct pull inventory; never upload/import these names
            elif advertised(page) != has_reviews:
                raise ReviewRelationConflict('review snapshot changed relation inventory')
            if table in TABLES or has_reviews:
                validate(page, table, after)
            head = page['head'] if head is None else head
            rows = page.get('rows', [])

            changes = [client._row_change(table, row) for row in rows]
            if partition is not None:
                changes = client.own_partition(conn, changes, partition)
            cursor = int((sync.sync_state(conn) or {}).get('cursor') or 0)
            changes = certified_page(conn, hub, board, changes)
            sync.apply_remote_changes(conn, changes, new_cursor=cursor, board=board, observers=observers,
                                      local_pending_wins=True)
            if table in TABLES:
                coverage.observe(conn, table, rows)
            count += len(rows)
            if not page.get('more'):
                break
            after = str(page['next'])
    coverage.require_complete()
    finish_rebuild(conn, hub, board, int(head or 0), partition=partition)
    return count
