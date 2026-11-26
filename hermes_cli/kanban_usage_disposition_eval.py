"""Claim-transaction historical permission, independent of raw accounting. [daveey]"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import time

from hermes_cli import kanban_usage_accounting as accounting
from hermes_cli import kanban_usage_certificate as cert
from hermes_cli.kanban_selfwork_exception import Refused, _strict


@dataclass
class Evaluation:
    raw_pending: list = field(default_factory=list)
    effective_pending: list = field(default_factory=list)
    disposed_unknown: list = field(default_factory=list)
    certificate_floor_pending: list = field(default_factory=list)
    policy_refs: list = field(default_factory=list)
    reason: str | None = None


def present(conn, task):
    return conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=? LIMIT 1',
                        (task, cert.ACTIVATED)).fetchone() is not None


def configured_home():
    from hermes_cli.config import load_config_readonly
    value = load_config_readonly().get('kanban', {}).get('self_work', {}).get('home')
    if (not isinstance(value, dict) or set(value) != {'gateway', 'profile', 'board'}
            or value['profile'] != 'default' or value['board'] != 'default'
            or not isinstance(value['gateway'], str) or not value['gateway']):
        raise Refused('historical_intake_home_unavailable')
    return value['gateway']


def _origin(conn, value):
    from hermes_cli import kanban_db_sync as sync
    return value or str((sync.sync_state(conn) or {}).get('gateway_id') or '')


def _custody(conn, task, rid, fields):
    """Every floor-bearing carrier must retain its original bound writer identity.

    This is a prerequisite, not new receipt ingestion or authority in JSON. The
    normal authenticated append/import still owns provenance on these rows.
    """
    starts = conn.execute("SELECT uid,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed'",
                          (task, rid)).fetchall()
    if not starts or any(not uid or not _origin(conn, origin) for uid, origin in starts):
        raise Refused('historical_run_source_unavailable')
    bound = set()
    for raw, origin in conn.execute(
            "SELECT payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound'",
            (task, rid)):
        value = _strict(raw.encode())
        if value.get('pid') and value.get('claim_lock') and _origin(conn, origin):
            bound.add((_origin(conn, origin), str(value['pid']), value['claim_lock']))
    for raw, origin in conn.execute(
            "SELECT payload,origin_gateway FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_result'",
            (task, rid)):
        value = _strict(raw.encode())
        usage = value.get('usage') if isinstance(value, dict) else None
        if not isinstance(usage, dict) or not set(usage) & set(fields):
            continue
        identity = (_origin(conn, origin), str(value.get('pid')), value.get('claim_lock'))
        if identity not in bound:
            raise Refused('historical_receipt_custody_unavailable')


def evaluate(conn, task, home):
    """Never cached or called outside the claim writer's snapshot.

    Receipts are reduced once by the ordinary MAX reducer. Certificates are NOT
    amounts to add, finalized usage or grants of a new accounting/spend window.
    """
    if not conn.in_transaction:
        raise Refused('historical_claim_transaction_required')
    raw = accounting.pending(conn, task)
    result = Evaluation(raw_pending=raw, effective_pending=list(raw))
    events = conn.execute('SELECT uid,payload,origin_gateway FROM task_events WHERE task_id=? AND kind=?',
                          (task, cert.ACTIVATED)).fetchall()
    if not events:
        return result
    seen, permitted = {}, set()
    try:
        for uid, payload, origin in events:
            value = _strict(payload.encode())
            entries = cert.activation(value, task, _origin(conn, origin), home, int(time.time()))
            selected = value['certificate']['selected']
            authority = value['certificate']['authority_kind']
            if authority in seen and seen[authority] != (value['policy_id'], payload):
                raise Refused('historical_activation_conflict')
            seen[authority] = (value['policy_id'], payload)
            rows = cert.closed_rows(conn, selected, target=task)[task]
            usages = accounting.receipts(conn, task, list(rows.values()))
            for entry in entries:
                rid = rows[entry['run_uid']]
                floor = entry['lower_bound']
                _custody(conn, task, rid, floor)
                missing = [key for key, number in floor.items()
                           if key not in usages.get(rid, {}) or usages[rid][key] < number]
                if missing:
                    result.certificate_floor_pending.append(dict(task=task, run_uid=entry['run_uid'], fields=missing))
                else:
                    permitted.add(rid)
                    if rid in raw and entry['run_uid'] not in result.disposed_unknown:
                        result.disposed_unknown.append(entry['run_uid'])
            result.policy_refs.append(dict(event_uid=uid, policy_id=value['policy_id']))
    except (Refused, ValueError, TypeError, KeyError, AttributeError) as exc:
        result.reason = str(exc) if isinstance(exc, Refused) else 'historical_certificate_invalid'
        # No partial union if ANY certificate fails, including a now-settled floor.
        result.disposed_unknown.clear()
        return result
    if result.certificate_floor_pending:
        result.reason = 'historical_usage_floor_pending'
        result.disposed_unknown.clear()
        return result
    result.effective_pending = [rid for rid in raw if rid not in permitted]
    return result
