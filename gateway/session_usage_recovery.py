"""Source owner recovery conserves reservations; epoch loss never proves zero. [daveey]"""
import json
import logging
import sqlite3
from pathlib import Path

from hermes_state_local import POLICY_PREFIX
from hermes_state_runtime import _epoch, RuntimeStoreError


def recover_required_usage(db, epoch):
    """Before authority publication, use durable native policy, not live sessions.

    Runtime writer -> board writer matches reservation ordering. A board COMMIT
    followed by runtime failure replays the same reservation-keyed UNKNOWN.
    """
    def write(runtime):
        _epoch(runtime, epoch)
        rows = runtime.execute('SELECT key,value FROM state_meta WHERE key>=? AND key<?',
                               (POLICY_PREFIX, POLICY_PREFIX + '\uffff')).fetchall()
        for key, raw in rows:
            # Local recovery owns diagnostics/quarantine for damaged receipts.
            # A corrupt neighbour must not prevent recovery of valid reservations;
            # skipping it here supplies no accounting finality or release authority.
            try:
                saved = json.loads(raw)
                policy = saved.get('policy', {}) if isinstance(saved, dict) else None
                if not isinstance(policy, dict) or policy.get('source') != 'kanban' or not policy.get('kanban_json'):
                    continue
                binding = json.loads(policy['kanban_json'])
            except (ValueError, TypeError):
                continue
            if not isinstance(binding, dict):
                continue
            if binding.get('usage_protocol') is None:
                continue
            try:
                if (type(binding['usage_protocol']) is not int or binding['usage_protocol'] != 2
                        or key != POLICY_PREFIX + saved['session_id']):
                    raise RuntimeStoreError('usage_recovery_policy_invalid')
                _recover_board(binding, saved['session_id'], epoch)
            except (RuntimeStoreError, OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
                # One unavailable/stale board cannot veto unrelated recovery.
                # Its original policy/reservation remains pending, unchanged.
                # Retry on the next owner epoch; never infer a final or no-turn.
                logging.getLogger(__name__).warning('usage_recovery_binding_pending: %s', type(exc).__name__)

    db._execute_write(write)


def _recover_board(binding, root_session, epoch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_usage_inventory import reservations
    from hermes_cli.kanban_usage_journal import records
    from hermes_cli.kanban_selfwork_local_source import digest
    path = Path(binding['db'])
    if not path.is_file():
        raise RuntimeStoreError('usage_recovery_board_unavailable')
    with connect_closing(path) as conn, kb.write_txn(conn):
        row = conn.execute('SELECT uid,claim_lock FROM task_runs WHERE task_id=? AND id=?',
                           (binding['task_id'], binding['run_id'])).fetchone()
        if not row or row[1] != binding['claim_lock']:
            raise RuntimeStoreError('usage_recovery_run_invalid')
        inventory = reservations(conn, binding['task_id'], binding['run_id'], row[0])
        closed = {(v['execution_id'], v['generation']) for _, v in records(conn, binding['task_id'], binding['run_id'], row[0])
                  if v['action'] == 'close_execution'}
        roots = {v['execution']['execution_id'] for v in inventory.values()
                 if v['execution']['session_id'] == root_session
                 and v['execution']['execution_id'].startswith('admission-worker:')}
        for key, reservation in inventory.items():
            execution = reservation['execution']
            if (reservation.get('required_protocol') != 2 or reservation['owner_epoch'] >= epoch or key in closed
                    or execution['execution_id'].split('/child:', 1)[0] not in roots):
                continue
            value = {k: reservation[k] for k in ('version', 'run_uid', 'claim_lock', 'execution', 'owner_epoch')}
            value.update(reservation_uid=reservation['event_uid'], reason='owner_epoch_released')
            value['record_digest'] = digest(value)
            old = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='usage_execution_unknown' "
                               "AND json_extract(payload,'$.reservation_uid')=?",
                               (binding['task_id'], binding['run_id'], reservation['event_uid'])).fetchall()
            if old:
                if len(old) != 1 or json.loads(old[0][0]) != value:
                    raise RuntimeStoreError('usage_recovery_conflict')
                continue
            kb._append_event(conn, binding['task_id'], 'usage_execution_unknown', value, run_id=binding['run_id'])
