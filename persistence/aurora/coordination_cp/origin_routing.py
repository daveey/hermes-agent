"""One conservative retained-route selector, including duplicate identity keys.

Never let Python's last-value JSON projection hide a route SQLite JSON1 can
select by its first duplicate. Relevant ambiguous identities refuse; unrelated
malformed route bytes are preserved without being interpreted as this origin.
"""
import json

from ...core.errors import AuthorityRefusal


class _Object(list):
    pass


def select(rows, session_id, route):
    result = []
    for row in rows:
        try:
            # SQLite JSON1 accepts a document ending at its first literal NUL.
            # Keep raw bytes in the closure; terminate only this predicate view.
            pairs = json.loads(row['entry_json'].split('\x00', 1)[0], object_pairs_hook=_Object)
        except (ValueError, TypeError, RecursionError):
            pairs = None
        identities = [value for key, value in pairs if key.split('\x00', 1)[0] == 'session_id'] if type(pairs) is _Object else []
        if row['session_key'] != route and session_id not in identities:
            continue
        if type(pairs) is not _Object:
            raise AuthorityRefusal('admission_conflict')
        values = {key: [v for k, v in pairs if k == key] for key in ('session_id', 'session_key')}
        if (values['session_id'] != [session_id] or values['session_key'] != [route]
                or row['session_key'] != route or any('\x00' in key for key, value in pairs)):
            raise AuthorityRefusal('admission_conflict')
        result.append(dict(row))
    return sorted(result, key=lambda row: (row['scope'], row['session_key']))
