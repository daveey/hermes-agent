"""Strict hosted wire contract; fixed fields only, no SQL evaluation."""
from __future__ import annotations

from typing import Any

from .._worker_graph_rows import Table, bad, rows

TABLES = (
    Table('hosted', 'hosted_room_member_sessions', 'hosted_room_member_sessions', {
        'session_id': 's',
        'source': 's',
        'title': 's?',
        'hidden': 'i',
        'started_at': 'f',
    }, ('session_id',)),
    Table('hosted', 'hosted_room_legacy_imports', 'hosted_room_legacy_imports', {
        'source': 's',
        'imported_at': 'f',
        'rooms': 'i',
    }, ('source',)),
    Table('hosted', 'hosted_rooms', 'hosted_rooms', {
        'room_id': 's',
        'name': 's',
        'members_json': 's',
        'authority_gateway_id': 's',
        'authority_epoch': 'i',
        'next_seq': 'i',
        'event_bytes': 'i',
        'revision': 'i',
        'created_at': 'f',
        'updated_at': 'f',
        'disbanded_at': 'f?',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_events', 'hosted_room_events', {
        'room_id': 's',
        'seq': 'i',
        'event_id': 's',
        'kind': 's',
        'actor_json': 's',
        'authority_epoch': 'i?',
        'payload_json': 's',
        'created_at': 'f',
    }, ('room_id', 'seq')),
    Table('hosted', 'hosted_room_retired_ids', 'hosted_room_retired_ids', {
        'room_id': 's',
        'retired_at': 'f',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_links', 'hosted_room_links', {
        'room_id': 's',
        'member_id': 's',
        'target_url': 's',
        'target_profile': 's',
        'grant': 's',
        'catalog_json': 's',
        'cancellation_scope_id': 's',
        'trace_id': 's',
        'transport_security': 's',
        'status': 's',
        'updated_at': 'f',
    }, ('room_id', 'member_id')),
    Table('hosted', 'hosted_room_remote_runs', 'hosted_room_remote_runs', {
        'room_id': 's',
        'home_install_id': 's',
        'authority_gateway_id': 's',
        'authority_epoch': 'i',
        'member_id': 's',
        'task_id': 's',
        'execution_generation': 'i',
        'target_install_id': 's',
        'target_profile': 's',
        'run_id': 's',
        'session_id': 's',
        'created_at': 'f',
        'updated_at': 'f',
    }, ('room_id', 'home_install_id', 'authority_gateway_id', 'authority_epoch', 'member_id', 'target_install_id', 'target_profile', 'task_id', 'execution_generation')),
    Table('hosted', 'hosted_room_revoked_grants', 'hosted_room_revoked_grants', {
        'scope_key': 's',
        'expires_at': 'f',
        'revoked_before': 'f',
    }, ('scope_key',)),
    Table('hosted', 'hosted_room_peer_reservations', 'hosted_room_peer_reservations', {
        'room_id': 's',
        'member_id': 's',
        'target_profile': 's',
        'authority_gateway_id': 's',
        'authority_epoch': 'i',
        'expires_at': 'f',
        'revoked_at': 'f?',
        'created_at': 'f',
        'updated_at': 'f',
    }, ('room_id', 'member_id', 'target_profile')),
    Table('hosted', 'hosted_room_owed_revokes', 'hosted_room_owed_revokes', {
        'room_id': 's',
        'member_id': 's',
        'grant_digest': 's',
        'target_url': 's',
        'grant': 's',
        'expires_at': 'f',
        'attempts': 'i',
        'next_attempt_at': 'f',
        'created_at': 'f',
        'held': 'i',
    }, ('room_id', 'member_id', 'grant_digest')),
    Table('hosted', 'hosted_room_driver_tasks', 'hosted_room_driver_tasks', {
        'room_id': 's',
        'task_id': 's',
        'thread_id': 's',
        'turn_id': 's',
        'source_event_seq': 'i',
        'payload_json': 's',
        'payload_digest': 's',
        'status': 's',
        'execution_generation': 'i',
        'cancel_generation': 'i',
        'run_gateway_id': 's?',
        'run_process_generation': 's?',
        'run_lease_generation': 'i?',
        'cancel_id': 's?',
        'settlement_id': 's?',
        'settlement_status': 's?',
        'result_json': 's?',
        'created_at': 'f',
        'updated_at': 'f',
        'started_at': 'f?',
        'terminal_at': 'f?',
        'indeterminate_at': 'f?',
    }, ('room_id', 'task_id')),
    Table('hosted', 'hosted_room_attachment_blobs', 'hosted_room_attachment_blobs', {
        'blob_id': 's',
        'sha256': 's',
        'size': 'i',
        'ref_count': 'i',
        'created_at': 'f',
    }, ('blob_id',)),
    Table('hosted', 'hosted_room_attachments', 'hosted_room_attachments', {
        'attachment_id': 's',
        'upload_id': 's',
        'room_id': 's',
        'event_id': 's?',
        'kind': 's',
        'name': 's',
        'size': 'i',
        'mime': 's',
        'sha256': 's',
        'blob_id': 's',
        'recipient_member_ids_json': 's',
        'viewer_access': 'i',
        'state': 's',
        'created_at': 'f',
        'updated_at': 'f',
        'expires_at': 'f?',
        'catalog_name': 's?',
    }, ('attachment_id',)),
    Table('hosted', 'hosted_room_driver_leases', 'hosted_room_driver_leases', {
        'room_id': 's',
        'gateway_id': 's',
        'authority_epoch': 'i',
        'process_generation': 's',
        'lease_generation': 'i',
        'expires_at': 'f',
        'acquired_at': 'f',
        'updated_at': 'f',
        'released_at': 'f?',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_policy_capacity', 'hosted_room_policy_capacity', {
        'singleton': 'i',
        'max_active_events': 'i',
    }, ('singleton',)),
    Table('hosted', 'hosted_room_policy_cursors', 'hosted_room_policy_cursors', {
        'room_id': 's',
        'through_seq': 'i',
        'stopped_through_seq': 'i',
        'updated_at': 'f',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_policy_threads', 'hosted_room_policy_threads', {
        'room_id': 's',
        'thread_id': 's',
        'discussion_event_id': 's',
        'latest_user_seq': 'i',
        'completed': 'i',
    }, ('room_id', 'thread_id')),
    Table('hosted', 'hosted_room_policy_events', 'hosted_room_policy_events', {
        'room_id': 's',
        'thread_id': 's',
        'discussion_event_id': 's',
        'seq': 'i',
        'event_json': 's',
    }, ('room_id', 'seq')),
    Table('hosted', 'hosted_room_policy_watermarks', 'hosted_room_policy_watermarks', {
        'room_id': 's',
        'thread_id': 's',
        'member_id': 's',
        'seen_through_seq': 'i',
    }, ('room_id', 'thread_id', 'member_id')),
    Table('hosted', 'hosted_room_policy_publications', 'hosted_room_policy_publications', {
        'room_id': 's',
        'task_id': 's',
        'kind': 's',
        'execution_generation': 'i',
        'seq': 'i',
    }, ('room_id', 'task_id', 'kind', 'execution_generation')),
    Table('hosted', 'hosted_room_policy_transcript', 'hosted_room_policy_transcript', {
        'room_id': 's',
        'thread_id': 's',
        'seq': 'i',
        'kind': 's',
        'settled_seq': 'i?',
    }, ('room_id', 'thread_id', 'seq')),
    Table('hosted', 'hosted_room_policy_transcript_state', 'hosted_room_policy_transcript_state', {
        'room_id': 's',
        'schema_version': 'i',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_replicas', 'hosted_room_replicas', {
        'room_id': 's',
        'name': 's',
        'members_json': 's',
        'authority_gateway_id': 's',
        'authority_epoch': 'i',
        'last_seq': 'i',
        'latest_seq': 'i',
        'event_bytes': 'i',
        'created_at': 'f',
        'updated_at': 'f',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_replica_events', 'hosted_room_replica_events', {
        'room_id': 's',
        'seq': 'i',
        'event_id': 's',
        'kind': 's',
        'actor_json': 's',
        'authority_epoch': 'i?',
        'payload_json': 's',
        'created_at': 'f',
    }, ('room_id', 'seq')),
    Table('hosted', 'hosted_room_router_claims', 'hosted_room_router_claims', {
        'room_id': 's',
        'discussion_event_id': 's',
        'owner': 's',
        'expires_at': 'f',
    }, ('room_id', 'discussion_event_id')),
    Table('hosted', 'hosted_room_gateway_handoffs', 'hosted_room_gateway_handoffs', {
        'room_id': 's',
        'handed_at': 'f',
    }, ('room_id',)),
    Table('hosted', 'hosted_room_work_records_source', 'hosted_room_work_records_source', {
        'room_id': 's',
        'revision': 'i',
        'digest': 's',
        'record_json': 's',
        'producer_gateway_id': 's',
        'producer_epoch': 'i',
        'disposition': 's',
    }, ('room_id', 'producer_gateway_id', 'producer_epoch')),
    Table('hosted', 'hosted_room_work_records_pending', 'hosted_room_work_records_pending', {
        'room_id': 's',
        'revision': 'i',
        'digest': 's',
        'record_json': 's',
        'producer_gateway_id': 's',
        'producer_epoch': 'i',
        'disposition': 's',
        'target_install_id': 's',
        'route_generation': 's',
        'status': 's',
    }, ('room_id', 'producer_gateway_id', 'producer_epoch', 'target_install_id')),
    Table('hosted', 'hosted_room_work_records_invalid', 'hosted_room_work_records_invalid', {
        'evidence_id': 'i',
        'source_table': 's',
        'room_id': 's',
        'revision': 'i',
        'digest': 's',
        'record_json': 's',
        'target_install_id': 's?',
        'route_generation': 's?',
        'status': 's?',
        'disposition': 's',
    }, ('evidence_id',)),
)

CHECKS = (
    ('hosted_rooms', 'authority_epoch', '>=', 1),
    ('hosted_rooms', 'next_seq', '>=', 1),
    ('hosted_rooms', 'event_bytes', '>=', 0),
    ('hosted_rooms', 'revision', '>=', 1),
    ('hosted_room_events', 'seq', '>=', 1),
    ('hosted_room_events', 'authority_epoch', '>=', 1),
    ('hosted_room_remote_runs', 'authority_epoch', '>=', 1),
    ('hosted_room_remote_runs', 'execution_generation', '>=', 1),
    ('hosted_room_peer_reservations', 'authority_epoch', '>=', 1),
    ('hosted_room_driver_tasks', 'source_event_seq', '>=', 1),
    ('hosted_room_driver_tasks', 'status', 'in', ('queued', 'running', 'settled', 'failed', 'cancelled', 'indeterminate', 'deferred', 'stopping')),
    ('hosted_room_driver_tasks', 'execution_generation', '>=', 0),
    ('hosted_room_driver_tasks', 'cancel_generation', '>=', 0),
    ('hosted_room_attachment_blobs', 'size', '>', 0),
    ('hosted_room_attachment_blobs', 'ref_count', '>', 0),
    ('hosted_room_attachments', 'size', '>', 0),
    ('hosted_room_attachments', 'viewer_access', 'in', (0, 1)),
    ('hosted_room_attachments', 'state', 'in', ('uploaded', 'committed', 'disbanded')),
    ('hosted_room_driver_leases', 'authority_epoch', '>=', 1),
    ('hosted_room_driver_leases', 'lease_generation', '>=', 1),
    ('hosted_room_policy_capacity', 'singleton', '=', 1),
    ('hosted_room_replicas', 'authority_epoch', '>=', 1),
    ('hosted_room_replicas', 'last_seq', '>=', 0),
    ('hosted_room_replica_events', 'seq', '>=', 1),
    ('hosted_room_work_records_source', 'disposition', 'in', ('current', 'superseded_authority', 'historical', 'invalid')),
    ('hosted_room_work_records_pending', 'disposition', 'in', ('current', 'superseded_authority', 'historical', 'invalid')),
    ('hosted_room_work_records_invalid', 'disposition', 'in', ('invalid',)),
)

UNIQUE = (('hosted_room_events', ('room_id', 'event_id')), ('hosted_room_driver_tasks', ('room_id', 'thread_id', 'turn_id')), ('hosted_room_attachment_blobs', ('sha256',)), ('hosted_room_attachments', ('room_id', 'upload_id')))

ROOM_CHILDREN = (
    "hosted_room_events", "hosted_room_driver_tasks", "hosted_room_driver_leases",
    "hosted_room_work_records_source", "hosted_room_work_records_pending",
)

def validate(value: Any, *, bounded: bool, placement: str) -> None:
    if placement not in ("profile", "shared"):
        raise ValueError("unknown hosted placement")
    if not isinstance(value, dict) or value.keys() != {t.label for t in TABLES}:
        raise bad()
    for table in TABLES:
        rows(value[table.label], table, bounded=bounded)
    for label, keys in UNIQUE:
        found = [tuple(row[key] for key in keys) for row in value[label]]
        found = [key for key in found if None not in key]
        if len(set(found)) != len(found):
            raise bad()
    for label, field, operator, bound in CHECKS:
        for row in value[label]:
            item = row[field]
            if item is None:
                continue
            if ((operator == "in" and item not in bound)
                    or (operator == ">=" and item < bound)
                    or (operator == ">" and item <= bound)
                    or (operator == "=" and item != bound)):
                raise bad()
    forbidden = ("hosted_room_member_sessions",) if placement == "shared" else (
        "hosted_room_legacy_imports", "hosted_room_gateway_handoffs")
    if any(value[label] for label in forbidden):
        raise bad()
    rooms = {row["room_id"] for row in value["hosted_rooms"]}
    if any(row["room_id"] not in rooms for label in ROOM_CHILDREN for row in value[label]):
        raise bad()
    blobs = {row["blob_id"] for row in value["hosted_room_attachment_blobs"]}
    if any(row["blob_id"] not in blobs for row in value["hosted_room_attachments"]):
        raise bad()
