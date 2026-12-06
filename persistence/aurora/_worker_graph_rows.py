"""Strict CP123 worker-graph wire rows (opaque TEXT, not JSON documents).

The paired ledger is the existing async_delegations/resumable_subagents pair.
This source-only schema intentionally does not import the unlanded B3 adapter.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ..core.errors import PermanentStoreError


@dataclass(frozen=True)
class Table:
    domain: str
    label: str
    sql: str
    columns: dict[str, str]
    keys: tuple[str, ...]
    cap: int = 10000


TABLES = (
    Table('metadata', 'entries', 'coordination', {'key': 's', 'value': 's'}, ('key',)),
    Table('authority', 'receipts', 'state_meta', {'key': 'u', 'value': 'u?'}, ('key',)),
    Table('authority', 'targets', 'binding_targets', {
        'session_id': 's', 'owner_id': 's', 'source': 's', 'route': 's?', 'title': 's?',
        'parent_session_id': 's?', 'started_at': 'f', 'ended_at': 'f?', 'end_reason': 's?',
    }, ('session_id',)),
    Table('authority', 'routing', 'gateway_routing', {
        'scope': 's', 'session_key': 's', 'entry_json': 's', 'updated_at': 'f',
    }, ('scope', 'session_key')),
    Table('authority', 'peers', 'routing_peers', {
        'session_id': 's', 'source': 's', 'created_source': 's?', 'user_id': 's?',
        'session_key': 's?', 'chat_id': 's?', 'chat_type': 's?', 'thread_id': 's?',
        'display_name': 's?', 'origin_json': 's?', 'profile_name': 's?',
        'transport_profile': 's?', 'started_at': 'f', 'last_activity_at': 'f?',
        'ended_at': 'f?', 'end_reason': 's?',
    }, ('session_id',)),
    Table('authority', 'epochs', 'runtime_epoch', {
        'singleton': 'i', 'epoch': 'i', 'instance_id': 's',
    }, ('singleton',), cap=1),
    Table('ledger', 'delegations', 'async_delegations', {
        'delegation_id': 's', 'origin_session': 's', 'origin_ui_session_id': 's',
        'parent_session_id': 's?', 'state': 's', 'dispatched_at': 'f', 'completed_at': 'f?',
        'updated_at': 'f', 'event_json': 's?', 'result_json': 's?', 'delivery_state': 's',
        'delivery_attempts': 'i', 'delivered_at': 'f?', 'owner_pid': 'i?',
        'owner_started_at': 'i?', 'task_json': 's?', 'owner_execution_id': 's?',
        'delivery_claim': 's?', 'delivery_claimed_at': 'f?', 'origin_session_id': 's',
    }, ('delegation_id',)),
    Table('ledger', 'subagents', 'resumable_subagents', {
        'subagent_id': 's', 'state': 's', 'pinned': 'i', 'stop_cause': 's?', 'owner_pid': 'i?',
        'owner_started_at': 'i?', 'record_json': 's', 'created_at': 'f',
        'updated_at': 'f', 'expires_at': 'f?',
    }, ('subagent_id',)),
    Table('workers', 'executions', 'worker_executions', {
        'execution_id': 's', 'session_id': 's', 'kind': 's', 'owner_epoch': 'i',
        'generation': 'i', 'status': 's', 'adoption_digest': 's', 'last_sequence': 'i',
    }, ('execution_id',)),
    Table('workers', 'receipts', 'worker_receipts', {
        'execution_id': 's', 'sequence': 'i', 'payload_digest': 's', 'result_json': 's',
    }, ('execution_id', 'sequence')),
    Table('workers', 'turn_leases', 'session_turn_leases', {
        'conversation_id': 's', 'holder': 's', 'acquired_at': 'f', 'expires_at': 'f',
    }, ('conversation_id',)),
    Table('workers', 'compression_locks', 'compression_locks', {
        'session_id': 's', 'holder': 's', 'acquired_at': 'f', 'expires_at': 'f',
    }, ('session_id',)),
    Table('workers', 'handoffs', 'session_handoffs', {
        'session_id': 's', 'handoff_state': 's?', 'handoff_platform': 's?',
        'handoff_error': 's?', 'title': 's?', 'started_at': 'f',
    }, ('session_id',)),
)
DOMAINS = ('metadata', 'authority', 'ledger', 'workers')


def bad() -> PermanentStoreError:
    return PermanentStoreError('Aurora worker graph has invalid envelope, rows or clocks')


def revision(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise bad()
    return value


def valid_value(value: Any, kind: str) -> bool:
    if value is None:
        return kind.endswith('?')
    if kind[0] in ('s', 'u'):
        # Only original raw state_meta cells use u: CP stores their strict UTF-8
        # bytes in BYTEA (receipt-bytes schema). Other PG TEXT still rejects NUL.
        if not isinstance(value, str) or (kind[0] == 's' and '\x00' in value):
            return False
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            return False
        return True
    if kind[0] == 'i':
        return type(value) is int and -(2**63) <= value < 2**63
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def rows(value: Any, table: Table, *, bounded: bool = True) -> list[dict[str, Any]]:
    if not isinstance(value, list) or (bounded and len(value) > table.cap):
        raise bad()
    seen = set()
    for row in value:
        if not isinstance(row, dict) or row.keys() != table.columns.keys():
            raise bad()
        if any(not valid_value(row[name], kind) for name, kind in table.columns.items()):
            raise bad()
        key = tuple(row[name] for name in table.keys)
        if key in seen:
            raise bad()
        seen.add(key)
        if table.domain == 'metadata' and not row['key']:
            raise bad()
    return value


def snapshots(value: Any, *, bounded: bool = True) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != set(DOMAINS):
        raise bad()
    for domain in DOMAINS:
        expected = {t.label for t in TABLES if t.domain == domain}
        if not isinstance(value[domain], dict) or value[domain].keys() != expected:
            raise bad()
    for table in TABLES:
        rows(value[table.domain][table.label], table, bounded=bounded)
    executions = {row['execution_id'] for row in value['workers']['executions']}
    if any(row['execution_id'] not in executions for row in value['workers']['receipts']):
        raise bad()
    return value


def clocks(value: Any) -> dict[str, int]:
    if not isinstance(value, dict) or value.keys() != set(DOMAINS):
        raise bad()
    return {domain: revision(value[domain]) for domain in DOMAINS}
