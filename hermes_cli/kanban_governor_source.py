"""Exhaustive qualification of lanes' selected canonical task source.

No HTTP or writes: callers hold the existing lanes read scope. A primary overlay
may select local histories, but its task facts must equal the canonical cut.
"""
from hermes_cli import kanban_governor_canonical as canonical


def rows(db, *, synced):
    fields = 'id,status,assignee' + (',sync_version' if synced else '')
    result = [dict(row) for row in db.execute('SELECT ' + fields + ' FROM tasks ORDER BY id')]
    if any(row['status'] not in canonical.STATUSES for row in result):
        raise ValueError('unknown task status invalidates completeness')
    return result


def qualify(local, evidence, *, board, gateway, head=None, expected=None):
    from hermes_cli.kanban_dispatch_owner import connection_db_path
    from hermes_cli.kanban_governor_observation import _mode
    from hermes_cli.kanban_lanes_sources import Sources, _deleted, _pending

    db = evidence.conn
    path = connection_db_path(db)
    synced = head is not None
    selected = rows(db, synced=synced)
    token = dict(path=str(path), inode=list(db._dispatch_identity), mode=_mode(db))
    # Persist JSON shapes, not Python tuples: documents survive wire round trips.
    token['mode'] = list(token['mode']) if token['mode'] else None
    if synced:
        mode = _mode(db)
        if not mode or mode[0] != board or mode[1] != gateway or mode[3] != head or mode[4]:
            raise ValueError('canonical revision or board identity mismatch')
        if db.execute('SELECT 1 FROM kanban_sync_outbox LIMIT 1').fetchone():
            raise ValueError('unsettled canonical task/feed cut')
        tuples = tuple(canonical.task_tuple(row) for row in selected)
        if expected is not None and tuples != tuple(tuple(row) for row in expected):
            raise ValueError('incomplete replica or canonical task revision mismatch')
        if isinstance(evidence, Sources):
            local_mode = _mode(local)
            if not local_mode or local_mode[:2] != (board, gateway) or local_mode[4]:
                raise ValueError('local overlay canonical identity mismatch')
            if _pending(local) or _deleted(local).intersection(row[0] for row in tuples):
                raise ValueError('unsettled local overlay task/feed cut')
            by_id = {row[0]: row for row in tuples}
            for row in rows(local, synced=True):
                item = canonical.task_tuple(row)
                remote = by_id.get(item[0])
                if remote is None or item[2] >= remote[2] and item != remote:
                    raise ValueError('selected local overlay differs from canonical task cut')
    elif db is not local:
        raise ValueError('native observation cannot certify a foreign replica')
    connection_db_path(db)
    return selected, token
