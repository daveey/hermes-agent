"""Scheduled waits may recur with identical wake/producer fields after a successor run."""
import pytest

from tests.hermes_cli import test_kanban_actionability_aurora_record as h
from tests.hermes_cli import test_kanban_actionability_aurora_schedule as scheduling


env = h.env


def setup_contract(applied):
    client = h.Client([scheduling.scheduled()])
    value = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    if applied:
        h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    return client, value


def successor(client):
    # CP PATCH preserves schedule metadata and increments version on every status transition.
    for status in ('ready', 'running', 'scheduled'):
        c = client.cards['t_1']
        c.update(status=status, version=c['version'] + 1)


def test_scheduled_unapplied_preview_cannot_cross_successor(env):
    client, value = setup_contract(False)
    successor(client)
    with pytest.raises(ValueError, match='stale'):
        h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)
    assert not client.patches


def test_scheduled_census_does_not_certify_successor_with_old_obligation(env):
    client, value = setup_contract(True)
    successor(client)
    assert h.record.recorded(client.cards['t_1']) is None
    row = h.aurora.report(client, now=h.NOW)['rows'][0]
    assert not any('#actionability_contract=' in ref for ref in row['source_refs'])
    fresh = h.record.preview(client, 't_1', now=h.NOW, **h.obligation())
    assert fresh['op_id'] != value['op_id']
    h.record.apply(client, fresh['op_id'], fresh['request_sha256'], now=h.NOW)
    assert h.record.recorded(client.cards['t_1'])['op_id'] == fresh['op_id']


def test_scheduled_old_obligation_cannot_escalate_successor(env):
    client, value = setup_contract(True)
    successor(client)
    with pytest.raises(ValueError, match='recorded on the card'):
        h.record.escalate(client, value['op_id'], value['request_sha256'], now=h.NOW + 3600)
    assert not client.comments


def test_unchanged_schedule_replays_and_escalates_once(env):
    client, value = setup_contract(True)
    client.add_comment('t_1', 'Owner discussion does not create a new park')
    assert h.record.recorded(client.cards['t_1'])
    assert h.record.apply(client, value['op_id'], value['request_sha256'], now=h.NOW)['replayed']
    for _ in range(2):
        h.record.escalate(client, value['op_id'], value['request_sha256'], now=h.NOW + 3600)
    assert len(client.patches) == 1
    assert len(client.comments['t_1']) == 2
