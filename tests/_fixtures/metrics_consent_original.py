"""Frozen original consent transaction for parity tests."""
from datetime import timedelta
from hermes_cli.observability.shared_metrics_sender import (
    MAX_OBS_ADVANCE_SECONDS, _isoformat, _parse_stamp, _utc_now,
)

def reconcile(connection, send_enabled, *, now=None):
    """Reconcile the consent-window table with the observed config state.

    THE ONLY writer of consent state; must run inside a write transaction. Idempotent in
    (config, now, store): call it from anywhere, any number of times, in any order.
    """
    stamp = _isoformat(now or _utc_now())
    raw_stamp = stamp  # pre-cap observation time, used to clamp closes
    previous_obs = connection.execute(
        "SELECT stamp FROM consent_marks WHERE name = 'obs'"
    ).fetchone()
    if previous_obs is not None:
        ceiling = _isoformat(
            _parse_stamp(str(previous_obs[0])) + timedelta(seconds=MAX_OBS_ADVANCE_SECONDS)
        )
        stamp = min(stamp, ceiling)
    connection.execute(
        """
        INSERT INTO consent_marks(name, stamp) VALUES ('obs', ?)
        ON CONFLICT(name) DO UPDATE SET stamp = MAX(consent_marks.stamp, excluded.stamp)
        """,
        (stamp,),
    )
    marks = dict(connection.execute("SELECT name, stamp FROM consent_marks").fetchall())
    obs = marks["obs"]  # >= stamp; immune to clock rollback
    data = marks.get("data")

    open_row = connection.execute(
        "SELECT rowid FROM send_consent_windows WHERE closed_at IS NULL"
    ).fetchone()

    if send_enabled:
        if open_row is None:
            opened = max(x for x in (obs, data) if x is not None)
            connection.execute(
                "INSERT INTO send_consent_windows(opened_at, last_confirmed_at)"
                " VALUES (?, ?)",
                (opened, opened),
            )
        else:
            connection.execute(
                "UPDATE send_consent_windows"
                " SET last_confirmed_at = MAX(last_confirmed_at, ?)"
                " WHERE rowid = ?",
                (obs, open_row[0]),
            )
    elif open_row is not None:
        # Close at the last CONFIRMED moment, never after the closing observation's RAW
        # stamp. Both clamps are load-bearing: last_confirmed_at means an unobserved gap
        # (machine off, hand-edited config) is never asserted as consented; the raw
        # (pre-cap) stamp pulls a glitched-forward last_confirmed_at back to the true
        # revoke moment. A rolled-back clock only closes EARLIER — fail-closed.
        connection.execute(
            "UPDATE send_consent_windows"
            " SET closed_at = MIN(last_confirmed_at, ?)"
            " WHERE rowid = ?",
            (raw_stamp, open_row[0]),
        )
