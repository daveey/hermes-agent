"""Frozen pre-batch rollup transaction for parity qualification only."""
import json
from hermes_cli.observability.shared_metrics import _compact_json
from hermes_cli.observability.shared_metrics_contract import (
    SUM_METRICS, client_resource_is_valid, counter_dimensions_are_valid,
)


def update_rollup(store, connection, state_key, update):
    row = connection.execute("SELECT value FROM telemetry_state WHERE key = ?", (state_key,)).fetchone()
    try:
        state = json.loads(row["value"]) if row is not None else None
    except (TypeError, ValueError):
        state = None
    new_state, rows = update(state if isinstance(state, dict) else None)
    valid = [r for r in rows if counter_dimensions_are_valid(r[0], r[1]) and client_resource_is_valid(r[2])
             and (len(r) == 4 or r[4] == 1 or (r[0] in SUM_METRICS and type(r[4]) is int and r[4] > 1))]
    if valid:
        store._install_id(connection)
    for metric, dimensions, resource, period, *amount in valid:
        store._record_counter_in_transaction(connection, metric, dimensions, resource, period, *amount)
    connection.execute("INSERT INTO telemetry_state(key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (state_key, _compact_json(new_state)))
