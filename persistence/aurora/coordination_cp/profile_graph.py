"""Pure profile-file graph cut; existing ledgers/authority are never mirrored.

Hosted shared placement is a separate physical source and not part of this cut.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .._worker_graph_rows import DOMAINS, Table, bad, revision, rows
from .transaction import GraphSnapshot, GraphTransaction

EXTRA_TABLES = (
    Table('topics', 'modes', 'telegram_dm_topic_mode', {
        'profile_name': 's', 'chat_id': 's', 'user_id': 's', 'enabled': 'i',
        'activated_at': 'f', 'updated_at': 'f', 'has_topics_enabled': 'i?',
        'allows_users_to_create_topics': 'i?', 'capability_checked_at': 'f?',
        'intro_message_id': 's?', 'pinned_message_id': 's?',
    }, ('profile_name', 'chat_id')),
    Table('topics', 'bindings', 'telegram_dm_topic_bindings', {
        'profile_name': 's', 'chat_id': 's', 'thread_id': 's', 'user_id': 's', 'session_key': 's',
        'session_id': 's', 'managed_mode': 's', 'linked_at': 'f', 'updated_at': 'f',
    }, ('profile_name', 'chat_id', 'thread_id')),
    Table('hygiene', 'entries', 'gateway_hygiene_state', {'session_key': 's', 'failure_streak': 'i'}, ('session_key',)),
    Table('gateway', 'obligations', 'delivery_obligations', {
        'obligation_id': 's', 'session_key': 's', 'platform': 's', 'chat_id': 's', 'thread_id': 's?',
        'content': 's', 'state': 's', 'attempts': 'i', 'created_at': 'f', 'updated_at': 'f',
        'owner_pid': 'i?', 'owner_started_at': 'i?', 'last_error': 's?', 'adapter_profile': 's?',
    }, ('obligation_id',)),
    Table('gateway', 'heartbeats', 'gateway_heartbeats', {
        'backend_id': 's', 'pid': 'i', 'started_at': 'f', 'last_heartbeat': 'f', 'profile': 's', 'host': 's',
    }, ('backend_id',)),
)
PROFILE_DOMAINS = (*DOMAINS, 'topics', 'hygiene', 'gateway')


def _extra(value: dict[str, Any], *, bounded: bool) -> None:
    for domain in PROFILE_DOMAINS[len(DOMAINS):]:
        expected = {table.label for table in EXTRA_TABLES if table.domain == domain}
        if not isinstance(value[domain], dict) or value[domain].keys() != expected:
            raise bad()
    for table in EXTRA_TABLES:
        rows(value[table.domain][table.label], table, bounded=bounded)
    if any(not row['session_key'] for row in value['hygiene']['entries']):
        raise bad()
    bindings = value['topics']['bindings']
    if len({row['session_id'] for row in bindings}) != len(bindings):
        raise bad()
    for row in value['topics']['modes']:
        for field in ('enabled', 'has_topics_enabled', 'allows_users_to_create_topics'):
            if row[field] is not None and not -(2**31) <= row[field] < 2**31:
                raise bad()


@dataclass
class ProfileSnapshot(GraphSnapshot):
    topics: dict[str, Any]
    hygiene: dict[str, Any]
    gateway: dict[str, Any]

    @classmethod
    def decode(cls, value: Any) -> ProfileSnapshot:
        if not isinstance(value, dict) or value.keys() != set(PROFILE_DOMAINS):
            raise bad()
        base = GraphSnapshot.decode({domain: value[domain] for domain in DOMAINS})
        _extra(value, bounded=False)
        return cls(**{domain: getattr(base, domain) for domain in DOMAINS},
                   **copy.deepcopy({domain: value[domain] for domain in PROFILE_DOMAINS[len(DOMAINS):]}))

    def wire(self) -> dict[str, Any]:
        value = {domain: getattr(self, domain) for domain in PROFILE_DOMAINS}
        _extra(value, bounded=True)
        return {**super().wire(), **copy.deepcopy({domain: value[domain] for domain in PROFILE_DOMAINS[len(DOMAINS):]})}


class ProfileTransaction(GraphTransaction[ProfileSnapshot]):
    path = 'profile-graph'
    domains = PROFILE_DOMAINS
    snapshot_type = ProfileSnapshot

    def _clocks(self, value: Any) -> dict[str, int]:
        if not isinstance(value, dict) or value.keys() != set(PROFILE_DOMAINS):
            raise bad()
        return {domain: revision(value[domain]) for domain in PROFILE_DOMAINS}
