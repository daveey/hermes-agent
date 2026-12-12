"""Client-side rollup reduction with a stateless, guarded atomic write cut."""
from __future__ import annotations

import json
import uuid

from persistence.core.errors import StoreUnavailable
from ..shared_metrics_contract import SUM_METRICS, client_resource_is_valid, counter_dimensions_are_valid


def update_rollup(store, connection, state_key, update):
    # The callback receives only its JSON state, not a database handle. Rerun it only
    # after an acknowledged CAS miss; a lost reply must escape without rereading.
    for _ in range(8):
        row = connection.read("SELECT value FROM telemetry_state WHERE key = ?", (state_key,)).fetchone()
        try:
            state = json.loads(row["value"]) if row is not None else None
        except (TypeError, ValueError):
            state = None
        new_state, rows = update(state if isinstance(state, dict) else None)
        valid = [r for r in rows if counter_dimensions_are_valid(r[0], r[1])
                 and client_resource_is_valid(r[2])
                 and (len(r) == 4 or r[4] == 1 or (r[0] in SUM_METRICS and type(r[4]) is int and r[4] > 1))]
        if row is None:
            predicate = "NOT EXISTS (SELECT 1 FROM telemetry_state WHERE key = ?)"
            guard = (state_key,)
        else:
            predicate = "EXISTS (SELECT 1 FROM telemetry_state WHERE key = ? AND value = ?)"
            guard = (state_key, row["value"])
        statements = []
        if valid:
            statements.append(("INSERT INTO telemetry_state(key, value) SELECT 'install_id', ? WHERE "
                               + predicate + " ON CONFLICT(key) DO NOTHING", (str(uuid.uuid4()), *guard)))
        for metric, dimensions, resource, period, *amount in valid:
            sql, params = store._counter_statement(metric, dimensions, resource, period, *amount)
            sql = sql.replace("VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                              "SELECT ?, ?, ?, ?, ?, ?, ?, ?, 0 WHERE " + predicate)
            statements.append((sql, (*params, *guard)))
        # Update the CAS key last so every preceding statement sees the same guard.
        statements.append(("INSERT INTO telemetry_state(key, value) SELECT ?, ? WHERE " + predicate
                           + " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                           (state_key, json.dumps(new_state, sort_keys=True, separators=(",", ":")), *guard)))
        if connection.exec_batch(statements)[-1].rowcount:
            return
    raise StoreUnavailable("shared metrics rollup contention")
