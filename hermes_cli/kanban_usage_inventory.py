"""Source-owner durable reservation inventory; never inferred from request starts. [daveey]"""
import json

from hermes_cli.kanban_selfwork_local_source import digest
from hermes_cli.kanban_usage_journal import _origin, _refuse, _scope

KIND = 'usage_worker_reserved'


def reservations(conn, task, run_id, run_uid):
    result = {}
    for uid, raw, origin in conn.execute(
            'SELECT uid,payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind=? ORDER BY id',
            (task, run_id, KIND)):
        try:
            value = json.loads(raw)
            key = (value['execution']['execution_id'], value['execution']['generation'])
            if (not uid or value['version'] != 2 or value['run_uid'] != run_uid
                    or value['record_digest'] != digest({k: v for k, v in value.items() if k != 'record_digest'})
                    or (origin or _origin(conn)) != _origin(conn) or key in result):
                _refuse('usage_reservation_conflict')
            result[key] = dict(event_uid=uid, **value)
        except (KeyError, ValueError, TypeError):
            _refuse('usage_reservation_invalid')
    return result


def reserve(conn, binding, execution, owner_epoch):
    """Trusted registration callback; caller holds board writer, before launch/adopt ACK."""
    if not conn.in_transaction or type(owner_epoch) is not int or owner_epoch < 1:
        _refuse('usage_writer_required')
    run = _scope(conn, binding, execution)
    old = reservations(conn, binding['task_id'], binding['run_id'], run[0])
    key = execution['execution_id'], execution['generation']
    value = dict(version=2, run_uid=run[0], claim_lock=binding['claim_lock'], execution=execution, owner_epoch=owner_epoch)
    if binding.get('usage_protocol') is not None:
        if type(binding['usage_protocol']) is not int or binding['usage_protocol'] != 2:
            _refuse('usage_protocol_required')
        value['required_protocol'] = 2
    value['record_digest'] = digest(value)
    if key in old:
        original = {k: v for k, v in old[key].items() if k != 'event_uid'}
        if ({k: v for k, v in original.items() if k not in ('owner_epoch', 'record_digest')} !=
                {k: v for k, v in value.items() if k not in ('owner_epoch', 'record_digest')}
                or owner_epoch < original['owner_epoch']):
            _refuse('usage_reservation_conflict')
        return  # re-adoption of the SAME process does not create another execution
    if run[2] != 'running' or run[4] is not None or conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_run_sealed'",
            (binding['task_id'], binding['run_id'])).fetchone():
        _refuse('usage_reservation_closed')
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, binding['task_id'], KIND, value, run_id=binding['run_id'])
