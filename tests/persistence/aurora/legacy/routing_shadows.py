"""Verified immutable local routing shadows beside independently writable routes.

A byte-equal save may preserve a frozen row without attempting SQL DML on it.
The original source guards remain authoritative for old and new identities.
"""
from persistence.aurora.coordination_cp import origin_source
from persistence.aurora.coordination_cp.transaction import Owner


def verified(conn, home):
    if not origin_source.table_exists(conn, origin_source.TABLE):
        return []
    markers = conn.execute(f'SELECT * FROM {origin_source.TABLE} LIMIT 1001').fetchall()
    if len(markers) > 1000:
        origin_source.refuse()
    rows = []
    for marker in markers:
        if marker['profile_home'] != str(home):
            origin_source.refuse()
        closure = origin_source._read(conn, Owner(marker['install_id'], marker['profile_home']),
                                      marker['session_id'], marker['epoch'])
        rows.extend(closure.rows()['routing'])
    return rows


def preserved_keys(conn, home, entries, scope):
    keys = set()
    for row in verified(conn, home):
        if row['scope'] != scope:
            continue
        key = row['session_key']
        if entries.get(key) != row['entry_json']:
            origin_source.refuse()
        keys.add(key)
    return keys


def exact_noop(conn, home, key, entry, scope):
    for row in verified(conn, home):
        if (row['scope'], row['session_key']) == (scope, key):
            if row['entry_json'] != entry:
                origin_source.refuse()
            return True
    return False
