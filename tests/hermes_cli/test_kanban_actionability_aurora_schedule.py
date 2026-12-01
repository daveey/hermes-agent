"""Recorded Aurora obligations bind the scheduled producer and keep their explicit deadline."""
import pytest

from tests.hermes_cli import test_kanban_actionability_aurora_record as helpers


env = helpers.env
Client, card, obligation = helpers.Client, helpers.card, helpers.obligation
NOW, record, aurora = helpers.NOW, helpers.record, helpers.aurora


def scheduled():
    return card('t_1', 'scheduled', metadata={
        'scheduled_until': NOW + 7 * 86400,
        'schedule_reason': 'Waiting for producer A',
        'wake_on_card': {'card_id': 't_A', 'until_statuses': ['done']},
        'wake_check': 'wait-check task t_A --until done',
    })


CHANGES = [
    {'schedule_reason': 'Waiting for producer B'},
    {'wake_on_card': {'card_id': 't_B', 'until_statuses': ['done']}},
    {'wake_on_card': {'card_id': 't_A', 'until_statuses': ['archived']}},
    {'wake_check': 'wait-check task t_B --until done'},
]


@pytest.mark.parametrize('change', CHANGES)
def test_changed_producer_invalidates_contract_and_refuses_escalation(env, change):
    client = Client([scheduled()])
    value = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    client.update_card('t_1', {'metadata': change})
    assert record.recorded(client.cards['t_1']) is None
    with pytest.raises(ValueError, match='before escalation'):
        record.escalate(client, value['op_id'], value['request_sha256'], now=NOW + 3600)
    assert not client.comments


@pytest.mark.parametrize('change', CHANGES)
def test_changed_producer_refuses_unapplied_preview(env, change):
    client = Client([scheduled()])
    value = record.preview(client, 't_1', now=NOW, **obligation())
    client.update_card('t_1', {'metadata': change})
    with pytest.raises(ValueError, match='stale'):
        record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    assert record.KEY not in client.cards['t_1']['metadata']


@pytest.mark.parametrize('deadline', [NOW + 3600, NOW + 8 * 86400])
def test_census_and_escalate_use_same_explicit_deadline(env, deadline):
    client = Client([scheduled()])
    value = record.preview(client, 't_1', now=NOW, **obligation(deadline=deadline))
    record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    before = aurora.report(client, now=deadline - 1)['rows'][0]
    assert before['escalation']['at'] == deadline
    assert 'escalation_overdue' not in before['violations']
    with pytest.raises(ValueError, match='not due'):
        record.escalate(client, value['op_id'], value['request_sha256'], now=deadline - 1)
    assert record.escalate(client, value['op_id'], value['request_sha256'], now=deadline)['state'] == 'escalated'
    row = aurora.report(client, now=deadline)['rows'][0]
    assert row['escalation']['at'] == deadline
    assert 'escalation_overdue' in row['violations']
    assert row['release'] == before['release']
    assert row['action'] == before['action']


def test_wake_observation_requires_fresh_preview_without_changing_schedule(env):
    client = Client([scheduled()])
    value = record.preview(client, 't_1', now=NOW, **obligation())
    record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    client.update_card('t_1', {'metadata': {'last_wake_rc': 1}})
    # The CP has no schedule generation separate from version. Conservatively invalidate any
    # PATCH, including an ordinary observation; do not guess that the schedule never recurred.
    assert record.recorded(client.cards['t_1']) is None
    with pytest.raises(ValueError, match='stale'):
        record.apply(client, value['op_id'], value['request_sha256'], now=NOW)
    with pytest.raises(ValueError, match='recorded on the card'):
        record.escalate(client, value['op_id'], value['request_sha256'], now=NOW + 3600)
    fresh = record.preview(client, 't_1', now=NOW, **obligation())
    assert fresh['op_id'] != value['op_id']
    record.apply(client, fresh['op_id'], fresh['request_sha256'], now=NOW)
    assert record.apply(client, fresh['op_id'], fresh['request_sha256'], now=NOW)['replayed']
    for _ in range(2):
        assert record.escalate(client, fresh['op_id'], fresh['request_sha256'], now=NOW + 3600)['state'] == 'escalated'
    assert len(client.comments['t_1']) == 1
    assert client.cards['t_1']['metadata']['last_wake_rc'] == 1
    assert client.cards['t_1']['metadata']['scheduled_until'] == NOW + 7 * 86400


def test_unrecorded_schedule_keeps_inferred_wake_deadline(env):
    client = Client([scheduled()])
    row = aurora.report(client, now=NOW)['rows'][0]
    assert row['escalation']['at'] == NOW + 7 * 86400 + 600
