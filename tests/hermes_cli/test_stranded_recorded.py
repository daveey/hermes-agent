"""Existing recorded evidence stays bound without installing any mutation API."""
from __future__ import annotations

from copy import deepcopy

import pytest

from hermes_cli.stranded.recorded import bound_facts, canonical, current_owner, digest, recorded


def existing_record(status='blocked'):
    card = {'id': 't_existing', 'version': 9, 'status': status, 'assignee': 'default',
            'blocked_at': 100, 'metadata': {'scheduled_until': 200, 'schedule_reason': 'producer'}}
    request = {'task_id': card['id'], 'facts': bound_facts(card), 'owner': current_owner(card), 'deadline_at': 300}
    record = {'version': 1, **request, 'request': deepcopy(request), 'request_sha256': digest(canonical(request)),
              'op_id': 'aa-existing', 'execution_authority': False}
    card['metadata']['actionability_contract'] = record
    card['version'] += 1
    return card


@pytest.mark.parametrize('status', ['todo', 'ready', 'running', 'scheduled', 'triage', 'blocked', 'review'])
def test_existing_record_accepts_exact_revision_and_rejects_later_edits(status):
    card = existing_record(status)
    assert recorded(card)['deadline_at'] == 300
    card['version'] += 1
    assert recorded(card) is None


@pytest.mark.parametrize('target,key,value', [
    ('card', 'assignee', 'other'), ('card', 'version', '10'), ('card', 'status', 'done'),
    ('record', 'task_id', 't_other'), ('record', 'request_sha256', 'wrong'),
    ('record', 'deadline_at', 301), ('record', 'deadline_at', True), ('record', 'deadline_at', 0),
    ('record', 'version', 2), ('record', 'request', []), ('record', 'facts', {}),
])
def test_stale_or_tampered_evidence_not_credited(target, key, value):
    card = existing_record()
    targets = {'card': card, 'record': card['metadata']['actionability_contract']}
    targets[target][key] = value
    assert recorded(card) is None


def test_scheduled_episode_and_owner_session_remain_bound():
    card = existing_record('scheduled')
    card['metadata']['wake_check'] = 'changed condition'
    assert recorded(card) is None
    card = existing_record()
    card['owning_session_id'] = 'another-owner'
    assert recorded(card) is None


def test_validator_is_read_only_and_excludes_recovery_writers():
    from hermes_cli.stranded import recorded as module
    card = existing_record()
    before = deepcopy(card)
    assert recorded(card)
    assert card == before
    assert all(not hasattr(module, name) for name in ('apply', 'preview', 'escalate', 'authorize'))


def test_kanban_wait_parked_card_binds_waits_without_legacy_metadata():
    card = {
        'id': 't_wait_rec',
        'version': 4,
        'status': 'scheduled',
        'assignee': 'default',
        'waits': [{
            'id': 'w-1',
            'kind': 'card_state',
            'state': 'waiting',
            'target_card_id': 't_dep',
            'wake_deadline_at': '2027-01-01T00:00:00Z',
            'predicate': {'wake_check': 'probe-v1'},
        }],
        'metadata': {},
    }
    facts = bound_facts(card)
    assert facts['scheduled_until'] is not None
    assert facts['scheduled_wait']['wait']['kind'] == 'card_state'
    assert facts['scheduled_wait']['wait']['target'] == 't_dep'
    assert facts['scheduled_wait']['wake_check'] == 'probe-v1'

    request = {'task_id': card['id'], 'facts': facts, 'owner': current_owner(card), 'deadline_at': 300}
    card['metadata']['actionability_contract'] = {
        'version': 1,
        **request,
        'request': deepcopy(request),
        'request_sha256': digest(canonical(request)),
        'op_id': 'aa-wait',
        'execution_authority': False,
    }
    card['version'] += 1
    assert recorded(card)['deadline_at'] == 300

    # Mutating the active wait invalidates the recorded contract
    card['waits'][0]['target_card_id'] = 't_other'
    assert recorded(card) is None
