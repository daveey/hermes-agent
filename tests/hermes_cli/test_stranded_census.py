"""Preserved pre-cutover Aurora census/projection regressions (read-only subset)."""
from __future__ import annotations
import sys
import types
from collections import Counter
import pytest
from hermes_cli.stranded import census as aurora
NOW = 1_796_000_000

class FakeHTTPError(RuntimeError):
    def __init__(self, status, message='boom'):
        super().__init__(message)
        self.status = status


def card(cid, status, **extra):
    base = {'id': cid, 'status': status, 'lane': 'default', 'assignee': 'default', 'owning_session_id': None,
            'created_at': '2026-11-30T00:00:00+00:00', 'block_kind': None, 'blocking_question': None,
            'unmet_dependencies': 0, 'current_run_id': None, 'lease_owner': None, 'lease_expires_at': None,
            'metadata': {}}
    base.update(extra)
    return base


class FakeClient:
    base_url = 'http://aurora.test'

    def __init__(self, cards, *, metrics=None, deps=None, missing=(), fail=None, metrics_seq=None):
        self.cards = {c['id']: c for c in cards}
        self._metrics = metrics
        self.metrics_seq = list(metrics_seq or [])
        self.deps = deps or {}
        self.missing = set(missing)
        self.fail = fail
        self.calls = []

    def metrics(self):
        self.calls.append('metrics')
        if self.fail:
            raise self.fail
        if self.metrics_seq:
            return self.metrics_seq.pop(0) if len(self.metrics_seq) > 1 else self.metrics_seq[0]
        if self._metrics is not None:
            return self._metrics
        return {'cards_by_status': dict(Counter(c['status'] for c in self.cards.values()))}

    def list_cards(self, *, status=None, lane=None, include_terminal=False, limit=500):
        self.calls.append(('list', status))
        return [c for c in self.cards.values() if c['status'] == status and (lane is None or c['lane'] == lane)]

    def get_card(self, cid):
        self.calls.append(('get', cid))
        if cid in self.missing:
            raise FakeHTTPError(404)
        return {'card': self.cards[cid], 'dependencies': self.deps.get(cid, [])}


@pytest.fixture
def adapter(monkeypatch):
    """Stand-in for the Aurora adapter overlay: its error type and selection only."""
    module = types.ModuleType('hermes_cli.aurora_kanban')
    module.AuroraKanbanError = FakeHTTPError
    module.is_enabled = lambda: True
    module.AuroraKanbanClient = lambda: pytest.fail('tests inject their own client')
    monkeypatch.setitem(sys.modules, 'hermes_cli.aurora_kanban', module)
    return module








def test_report_covers_every_aurora_nonterminal_card_with_explicit_fields(adapter):
    cards = [
        card('t_a', 'running', current_run_id='r1', lease_owner='worker-a1',
             lease_expires_at='2027-01-15T00:00:00+00:00'),
        card('t_b', 'blocked', block_kind='human', blocking_question='Approve the merge?'),
        card('t_c', 'todo', unmet_dependencies=1, block_kind='dependency'),
        card('t_d', 'scheduled', metadata={'scheduled_until': '2027-01-01T00:00:00Z', 'schedule_reason': 'CI'}),
        card('t_e', 'scheduled', metadata={'wake_on_card': {'card_id': 't_b'}, 'schedule_reason': 'after t_b'}),
        card('t_f', 'triage', assignee=None, owning_session_id='sess-1'),
        card('t_g', 'blocked', assignee=None),
    ]
    client = FakeClient(cards, deps={'t_c': ['t_b']})
    result = aurora.report(client, limit=1000, now=NOW)
    assert result['source'] == 'aurora' and result['census_complete'] is True
    assert result['scanned_count'] == result['total_nonterminal'] == result['aurora_nonterminal_count'] == 7
    assert result['has_more'] is False and result['next_after'] is None
    rows = {r['task_id']: r for r in result['rows']}
    assert set(rows) == {c['id'] for c in cards}
    for row in rows.values():
        assert row['source'] == 'aurora'
        assert all((isinstance(v, str) and v) or (isinstance(v, int) and v > 0) for v in row['summary'].values())
    assert rows['t_b']['action'] == 'supply_recorded_human_step'
    assert rows['t_c']['action'] == 'satisfy_dependency'
    assert rows['t_c']['blocker']['prerequisite'] == 't_b (blocked)'
    assert rows['t_d']['action'] == 'wait_for_named_producer'
    assert rows['t_d']['summary']['deadline'] == (aurora._epoch('2027-01-01T00:00:00Z') or 0) + 600
    assert rows['t_e']['blocker']['trigger'].startswith('Recorded card producer t_b')
    assert rows['t_a']['action'] == 'execute_current_scope'
    assert rows['t_a']['summary']['deadline'] == 'not_required'
    assert rows['t_f']['summary']['owner'] == 'sess-1'
    assert 'owner_missing' in rows['t_g']['violations']
    assert rows['t_g']['summary']['owner'] == 'UNKNOWN'
    assert rows['t_b']['summary']['deadline'] == 'UNKNOWN'  # Aurora records no escalation deadline
    assert 'escalation_deadline_missing' in rows['t_b']['violations']


@pytest.mark.parametrize('status', ['ready', 'running'])
def test_session_owned_executor_is_not_an_administrative_wait(adapter, status):
    client = FakeClient([card('t_session', status, assignee=None, owning_session_id='sess-1',
                              current_run_id='r1', lease_owner='worker', lease_expires_at=NOW + 60)])
    row = aurora.report(client, now=NOW)['rows'][0]
    assert row['owner'] == {'kind': 'owning_session', 'refs': ['sess-1']}
    assert row['action'] == 'execute_current_scope'
    assert row['violations'] == []
    assert row['summary']['deadline'] == 'not_required'
    assert row['escalation']['at'] is None
    assert row['evidence_state'] == 'unknown'  # no admission or process-liveness assertion


@pytest.mark.parametrize('missing', [
    {'current_run_id': None}, {'lease_owner': None}, {'lease_expires_at': NOW},
    {'lease_expires_at': None}, {'lease_expires_at': 'malformed'},
])
def test_session_owned_running_card_still_needs_a_current_lease(adapter, missing):
    payload = card('t_session', 'running', assignee=None, owning_session_id='sess-1',
                   current_run_id='r1', lease_owner='worker', lease_expires_at=NOW + 60)
    payload.update(missing)
    row = aurora.report(FakeClient([payload]), now=NOW)['rows'][0]
    assert 'running_without_current_run' in row['violations']
    assert 'escalation_deadline_missing' in row['violations']
    assert row['escalation']['state'] == 'unavailable'


def test_expired_lease_running_card_is_flagged_not_live(adapter):
    client = FakeClient([card('t_a', 'running', current_run_id='r1', lease_owner='w',
                              lease_expires_at='2020-01-01T00:00:00Z')])
    row = aurora.report(client, now=NOW)['rows'][0]
    assert 'running_without_current_run' in row['violations']


def test_absent_parent_stays_unknown_never_satisfied(adapter):
    client = FakeClient([card('t_c', 'todo', unmet_dependencies=1)], deps={'t_c': ['t_gone']}, missing={'t_gone'})
    row = aurora.report(client, now=NOW)['rows'][0]
    assert row['evidence_state'] == 'unknown'
    assert row['dependencies'][0]['task_id'] == 't_gone'
    assert 'absent from Aurora' in row['summary']['trigger']


def test_unmet_count_without_open_parent_is_unknown(adapter):
    terminal = card('t_p', 'done')
    client = FakeClient([card('t_c', 'todo', unmet_dependencies=1)], deps={'t_c': ['t_p']})
    client.cards['t_p'] = terminal  # listed only through get_card
    client._metrics = {'cards_by_status': {'todo': 1, 'done': 1}}
    row = aurora.report(client, now=NOW)['rows'][0]
    assert row['evidence_state'] == 'unknown'
    # The projection's missing deadline also marks UNKNOWN; pin the dependency reader's own verdict.
    assert aurora._dependencies(client, client.cards['t_c'], {}, {}) == ([], True)


def test_pagination_counts_cover_whole_census(adapter):
    client = FakeClient([card(f't_{i}', 'todo') for i in range(5)])
    result = aurora.report(client, limit=2, after='t_1', now=NOW)
    assert result['scanned_count'] == 5
    assert [r['task_id'] for r in result['rows']] == ['t_2', 't_3']
    assert result['has_more'] is True and result['next_after'] == 't_3'


@pytest.mark.parametrize('metrics, match', [
    ({'cards_by_status': {'todo': 5}}, 'did not converge'),            # list lost cards: the false zero
    ({}, 'no cards_by_status'),
    ({'cards_by_status': {'todo': 0, 'paused': 2}}, 'unclassified status'),
    ({'cards_by_status': {'todo': '0'}}, 'malformed'),
])
def test_unproven_census_refuses(adapter, metrics, match):
    client = FakeClient([], metrics=metrics)
    with pytest.raises(aurora.AuroraCensusError, match=match):
        aurora.report(client, now=NOW)


def test_full_unpaginated_page_refuses(adapter):
    client = FakeClient([card(f't_{i:04d}', 'todo') for i in range(aurora.PAGE_LIMIT)])
    with pytest.raises(aurora.AuroraCensusError, match='unpaginated API limit'):
        aurora.report(client, now=NOW)


def test_terminal_metrics_do_not_count(adapter):
    client = FakeClient([card('t_a', 'todo')], metrics={'cards_by_status': {'todo': 1, 'done': 9, 'archived': 3}})
    assert aurora.report(client, now=NOW)['aurora_nonterminal_count'] == 1


def test_metrics_change_retries_until_whole_status_vector_converges(adapter):
    # Same total, different status: total-only comparison must not certify it.
    todo = {'cards_by_status': {'todo': 1}}
    blocked = {'cards_by_status': {'blocked': 1}}
    client = FakeClient([card('t_a', 'todo')], metrics_seq=[blocked, todo, todo, todo])
    result = aurora.report(client, now=NOW)
    assert result['per_status'] == {'todo': 1}
    assert result['scanned_count'] == 1
    assert client.calls.count('metrics') == 4
    assert client.calls.count(('list', 'todo')) == 2


def test_continuously_changing_metrics_refuses_instead_of_false_complete(adapter):
    todo = {'cards_by_status': {'todo': 1}}
    blocked = {'cards_by_status': {'blocked': 1}}
    client = FakeClient([card('t_a', 'todo')], metrics_seq=[todo, blocked] * 3)
    with pytest.raises(aurora.AuroraCensusError, match='did not converge after 3 attempts'):
        aurora.report(client, now=NOW)
    assert client.calls.count('metrics') == 6


def test_lane_census_uses_only_matching_lane_counts_and_rows(adapter):
    metrics = {'cards_by_status': {'todo': 900}, 'open_cards_by_lane': [
        {'lane': 'wanted', 'status': 'todo', 'count': 1},
        {'lane': 'other', 'status': 'todo', 'count': 899},
        {'lane': 'other', 'status': 'paused', 'count': 'unknown'},
    ]}
    client = FakeClient([card('t_a', 'todo', lane='wanted'), card('t_b', 'todo', lane='other')], metrics=metrics)
    result = aurora.report(client, lane='wanted', now=NOW)
    assert result['board'] == 'wanted'
    assert result['total_nonterminal'] == result['scanned_count'] == 1
    assert [row['task_id'] for row in result['rows']] == ['t_a']


def test_foreign_lane_row_refuses_even_when_count_matches(adapter, monkeypatch):
    client = FakeClient([card('t_foreign', 'todo', lane='other')], metrics={
        'open_cards_by_lane': [{'lane': 'wanted', 'status': 'todo', 'count': 1}]})
    original = client.list_cards
    monkeypatch.setattr(client, 'list_cards', lambda **kw: original(**{**kw, 'lane': None}))
    with pytest.raises(aurora.AuroraCensusError, match='from lane'):
        aurora.report(client, lane='wanted', now=NOW)


def test_probe_only_wait_stays_unknown_and_read_only(adapter, monkeypatch):
    from copy import deepcopy
    import subprocess

    # This is recorded text, never a command the diagnostic is allowed to run.
    client = FakeClient([card('t_probe', 'scheduled', assignee=None,
                              metadata={'wake_check': 'fixture-probe --ready'})])
    before = deepcopy(client.cards)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('census executed wake_check'))
    result = aurora.report(client, now=NOW)
    row = result['rows'][0]
    assert row['evidence_state'] == 'unknown'
    assert 'scheduled_wake_missing' in row['violations']
    assert row['summary']['owner'] == row['summary']['deadline'] == 'UNKNOWN'
    assert result['read_only'] is True and result['admission_authority'] is False
    assert client.cards == before
    assert all(call == 'metrics' or call[0] == 'list' for call in client.calls)


def test_kanban_wait_parked_cards_read_waits_without_legacy_metadata(adapter):
    cards = [
        card(
            't_wait_ci',
            'scheduled',
            waits=[{
                'id': 'w-ci',
                'kind': 'github_pr_checks',
                'state': 'waiting',
                'repo': 'softmax-universe/daveey-hermes',
                'pr_number': 5040,
                'wake_deadline_at': '2027-01-01T00:00:00Z',
                'note': 'Waiting on PR #5040 checks',
            }],
            metadata={},
        ),
        card(
            't_wait_card_state',
            'scheduled',
            waits=[{
                'id': 'w-card',
                'kind': 'card_state',
                'state': 'waiting',
                'target_card_id': 't_prereq_1',
                'wake_deadline_at': '2027-01-01T00:00:00Z',
                'note': 'Waiting on t_prereq_1',
            }],
            metadata={},
        ),
        card(
            't_wait_card_comment',
            'scheduled',
            waits=[{
                'id': 'w-comment',
                'kind': 'card_comment',
                'state': 'waiting',
                'target_card_id': 't_peer_2',
                'wake_deadline_at': '2027-01-01T00:00:00Z',
            }],
            metadata={},
        ),
        card(
            't_wait_timer',
            'scheduled',
            waits=[{
                'id': 'w-timer',
                'kind': 'timer',
                'state': 'waiting',
                'wake_deadline_at': '2027-01-01T00:00:00Z',
                'note': 'Soak window',
                'predicate': {'clock_only': True},
            }],
            # Stale legacy metadata must lose to active card.waits
            metadata={'scheduled_until': '2026-01-01T00:00:00Z', 'wake_on_card': {'card_id': 't_stale'}},
        ),
    ]
    result = aurora.report(FakeClient(cards), now=NOW)
    rows = {r['task_id']: r for r in result['rows']}
    expected_wake = aurora._epoch('2027-01-01T00:00:00Z')
    assert expected_wake is not None

    for cid in ('t_wait_ci', 't_wait_card_state', 't_wait_card_comment', 't_wait_timer'):
        assert rows[cid]['action'] == 'wait_for_named_producer', (cid, rows[cid])
        assert 'scheduled_wake_missing' not in rows[cid]['violations'], (cid, rows[cid])
        assert 'recovery_trigger_missing' not in rows[cid]['violations'], (cid, rows[cid])
        assert 'schedule_producer_malformed' not in rows[cid]['violations'], (cid, rows[cid])
        assert rows[cid]['summary']['deadline'] == expected_wake + 600

    assert rows['t_wait_ci']['blocker']['trigger'] == 'Recorded ci producer softmax-universe/daveey-hermes#5040'
    assert rows['t_wait_card_state']['blocker']['trigger'] == 'Recorded card producer t_prereq_1'
    assert rows['t_wait_card_comment']['blocker']['trigger'] == 'Recorded card producer t_peer_2'
    assert rows['t_wait_timer']['blocker']['trigger'] == f'Recorded clock reaches {expected_wake}'
