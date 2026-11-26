"""Original local accounting custody, fixed at event birth, never on echo."""

_KINDS = frozenset({
    'usage_worker_reserved', 'usage_execution_unknown', 'usage_execution_started',
    'usage_request_started', 'usage_request_observed', 'usage_execution_closed',
    'usage_run_sealed', 'worker_result', 'worker_bound', 'owner_admitted',
})


def local_origin(conn, kind):
    """Called only by the ordinary ORIGINAL append, not remote row application.

    Missing identity stays NULL. Neither an incoming wire nor later identity
    assignment may retroactively authenticate a historical NULL-origin event.
    """
    if kind not in _KINDS:
        return None
    from hermes_cli.kanban_db_sync import sync_state
    state = sync_state(conn)
    value = state.get('gateway_id') if state else None
    return value if isinstance(value, str) and value else None
