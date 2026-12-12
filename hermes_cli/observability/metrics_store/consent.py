"""Consent reconciliation in one bounded stateless write, after an optimistic observation."""
from datetime import timedelta

from persistence.core.errors import StoreUnavailable


def reconcile(connection, send_enabled, *, now=None):
    # Keep timestamp parsing identical to the original transaction writer.
    from ..shared_metrics_sender import MAX_OBS_ADVANCE_SECONDS, _isoformat, _parse_stamp, _utc_now

    raw_stamp = _isoformat(now or _utc_now())
    for _ in range(8):
        row = connection.read("SELECT stamp FROM consent_marks WHERE name = 'obs'").fetchone()
        previous = row[0] if row is not None else None
        stamp = raw_stamp
        if previous is not None:
            ceiling = _isoformat(_parse_stamp(str(previous)) + timedelta(seconds=MAX_OBS_ADVANCE_SECONDS))
            stamp = min(stamp, ceiling)
        obs = max(previous, stamp) if previous is not None else stamp
        if previous is None:
            guard, parameters = "NOT EXISTS (SELECT 1 FROM consent_marks WHERE name = 'obs')", ()
        else:
            guard = "EXISTS (SELECT 1 FROM consent_marks WHERE name = 'obs' AND stamp = ?)"
            parameters = (previous,)
        first_open = "SELECT rowid FROM send_consent_windows WHERE closed_at IS NULL LIMIT 1"
        if send_enabled:
            statements = [
                ("UPDATE send_consent_windows SET last_confirmed_at = MAX(last_confirmed_at, ?) "
                 f"WHERE rowid = ({first_open}) AND {guard}", (obs, *parameters)),
                ("INSERT INTO send_consent_windows(opened_at, last_confirmed_at) "
                 "SELECT MAX(?, COALESCE((SELECT stamp FROM consent_marks WHERE name = 'data'), ?)), "
                 "MAX(?, COALESCE((SELECT stamp FROM consent_marks WHERE name = 'data'), ?)) "
                 f"WHERE NOT EXISTS ({first_open}) AND {guard}", (obs, obs, obs, obs, *parameters)),
            ]
        else:
            statements = [
                ("UPDATE send_consent_windows SET closed_at = MIN(last_confirmed_at, ?) "
                 f"WHERE rowid = ({first_open}) AND {guard}", (raw_stamp, *parameters)),
            ]
        # Update the CAS operand last: every preceding statement sees the same guard
        # under the batch's existing per-scope writer lock. A miss changes nothing.
        statements.append((
            f"INSERT INTO consent_marks(name, stamp) SELECT 'obs', ? WHERE {guard} "
            "ON CONFLICT(name) DO UPDATE SET stamp = excluded.stamp", (obs, *parameters),
        ))
        results = connection.exec_batch(statements)
        if results[-1].rowcount:
            return
        # Only an acknowledged CAS miss permits a fresh observation. Lost replies raise.
    raise StoreUnavailable("shared metrics consent contention")
