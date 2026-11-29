"""Bounded captured-row transport evidence, not nullable schema or insertion order. [daveey]"""
from hermes_cli.kanban_execution_source import _payload


def sync_state(conn, columns):
    if not columns:
        return False
    if 'mode' not in columns:
        return True  # copied/partial state is uncertainty, not proof of an untouched local board
    row = conn.execute('SELECT mode FROM kanban_sync_state LIMIT 1').fetchone()
    return row is None or row[0] not in ('off', 'shadow')


def transported(events, *, run_uid_column, state):
    if run_uid_column or state:
        return True
    for event in events:
        if event.get('uid') is not None:
            return True
        raw = event.get('payload')
        payload = _payload(raw)
        if payload is not None and '_recovery_history_v1' in payload:
            return True
        if payload is None and isinstance(raw, str) and '"_recovery_history_v1"' in raw:
            return True  # malformed/clipped causal history remains unprovable
    return False
