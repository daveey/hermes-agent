"""Additive CI meter evidence, independent of external-wait verdicts. [daveey]"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_ci_progress as kcp
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_external_watch as kew
from hermes_cli.kanban_external_adapters import github
from hermes_cli.kanban_session_wait_rows import _local_wait_info
from tests.hermes_cli import test_kanban_external_adapters as adapters
from tests.hermes_cli import test_kanban_external_watch as watch

kanban_home = watch.kanban_home
clock = watch.clock

CASES = [
    ([('completed', 'success'), ('completed', 'neutral'), ('completed', 'skipped')],
     {'total': 3, 'passed': 3, 'failed': 0, 'running': 0}),
    ([('completed', 'success'), ('in_progress', None), ('queued', None)],
     {'total': 3, 'passed': 1, 'failed': 0, 'running': 2}),
    ([('completed', 'success'), ('completed', 'failure')],
     {'total': 2, 'passed': 1, 'failed': 1, 'running': 0}),
    ([], None),
]


def _items(states):
    return [{'id': i + 1, 'workflow_id': i + 1, 'name': f'check-{i}', 'status': status,
             'conclusion': conclusion, 'updated_at': adapters._iso(600)}
            for i, (status, conclusion) in enumerate(states)]


def _assert_counts(poll, expected):
    if expected is None:
        assert 'checks' not in poll
    else:
        assert poll['checks'] == expected


@pytest.mark.parametrize('states,expected', CASES, ids=['pass', 'mixed', 'failed', 'empty'])
def test_run_counts(states, expected):
    gh = adapters.FakeGitHub()
    gh.jobs = [adapters._job(status, conclusion, age=30) for status, conclusion in states]
    gh.run = {'status': 'completed', 'conclusion': 'success'}
    _assert_counts(gh.poll().poll, expected)


@pytest.mark.parametrize('required', [False, True], ids=['workflows', 'check-runs'])
@pytest.mark.parametrize('states,expected', CASES, ids=['pass', 'mixed', 'failed', 'empty'])
def test_pr_counts(monkeypatch, states, expected, required):
    github._REQUIRED.clear()
    items = _items(states)
    routes = {
        f'repos/{adapters.REPO}/pulls/12': adapters._pr(),
        f'repos/{adapters.REPO}/actions/runs?': {'workflow_runs': items},
        f'repos/{adapters.REPO}/branches/': {
            'protection': {'required_status_checks': {'contexts': ['check-0'] if required else []}}},
        f'repos/{adapters.REPO}/rules/': [],
        f'repos/{adapters.REPO}/commits/{adapters.HEAD}/check-runs': {'check_runs': items},
        f'repos/{adapters.REPO}/commits/{adapters.HEAD}/status': {'statuses': []},
    }
    monkeypatch.setattr(kcp, '_gh_api', adapters._api(routes))
    got = github.poll(f'{adapters.REPO}/pull/12', now=adapters.NOW,
                      fetch=lambda repo, run: {'jobs': [adapters._job('queued', age=30)]})
    _assert_counts(got.poll, expected)


@pytest.mark.parametrize('conclusion', ['cancelled', 'timed_out', 'action_required', 'startup_failure', 'stale'])
def test_unsuccessful_conclusions_count_as_failed(conclusion):
    gh = adapters.FakeGitHub()
    gh.jobs = [adapters._job('completed', conclusion)]
    gh.run = {'status': 'completed', 'conclusion': conclusion}
    assert gh.poll().poll['checks'] == {'total': 1, 'passed': 0, 'failed': 1, 'running': 0}


@pytest.mark.parametrize('conclusion', ['success', 'failure'])
def test_unfinished_check_conclusion_is_not_terminal_evidence(conclusion):
    assert github._check_counts(_items([('in_progress', conclusion)])) == {
        'checks': {'total': 1, 'passed': 0, 'failed': 0, 'running': 1}}


def test_non_check_entries_do_not_create_a_meter():
    assert github._check_counts([None, 'invalid', 1]) == {}
    assert github._check_counts([None, *_items([('completed', 'success')])]) == {
        'checks': {'total': 1, 'passed': 1, 'failed': 0, 'running': 0}}


def test_unknown_conclusion_is_not_reported_as_passed():
    gh = adapters.FakeGitHub()
    gh.jobs = [adapters._job('completed', None)]
    gh.run = {'status': 'completed', 'conclusion': None}
    assert gh.poll().poll['checks'] == {'total': 1, 'passed': 0, 'failed': 0, 'running': 1}


def test_degraded_run_retains_queued_counts():
    gh = adapters.FakeGitHub()
    gh.jobs = [adapters._job('queued', age=2400)]
    got = gh.poll()
    assert got.poll['service'] == 'degraded'
    assert got.poll['checks'] == {'total': 1, 'passed': 0, 'failed': 0, 'running': 1}


def test_whole_commit_counts_use_deciding_runs():
    items = _items([('completed', 'success'), ('queued', None), ('completed', 'cancelled')])
    # This obsolete failed attempt must not count alongside its replacement.
    items.append({**items[0], 'id': 0, 'conclusion': 'failure'})
    got = github.poll_commit(adapters.REPO, adapters.HEAD, 1,
                             api=lambda path: {'workflow_runs': items})
    assert got.poll['checks'] == {'total': 3, 'passed': 1, 'failed': 1, 'running': 1}
    assert got.poll['job'] == 'cancelled'


def test_required_check_meter_includes_optional_checks_without_superseded_attempts(monkeypatch):
    github._REQUIRED.clear()
    items = _items([('completed', 'success'), ('queued', None)])
    items.append({**items[0], 'id': 0, 'conclusion': 'failure'})
    api = adapters._api({
        f'repos/{adapters.REPO}/pulls/12': adapters._pr(),
        f'repos/{adapters.REPO}/actions/runs?': {'workflow_runs': _items([('completed', 'success')])},
        f'repos/{adapters.REPO}/branches/': {
            'protection': {'required_status_checks': {'contexts': ['check-0']}}},
        f'repos/{adapters.REPO}/rules/': [],
        f'repos/{adapters.REPO}/commits/{adapters.HEAD}/check-runs': {'check_runs': items},
    })
    monkeypatch.setattr(kcp, '_gh_api', api)
    got = github.poll(f'{adapters.REPO}/pull/12', now=adapters.NOW)
    assert got.poll['job'] == 'succeeded'  # optional queued check never changes the verdict
    assert got.poll['checks'] == {'total': 2, 'passed': 1, 'failed': 0, 'running': 1}


@pytest.mark.parametrize('total', [3, 101], ids=['complete', 'truncated'])
def test_required_meter_preserves_suites_and_omits_partial_pages(total):
    github._REQUIRED.clear()
    items = _items([('completed', 'success'), ('completed', 'failure'), ('completed', 'success')])
    # Different suites may use the same job name; an older attempt in one suite is superseded.
    for item, suite in zip(items, [10, 20, 20]):
        item.update(name='shared', check_suite={'id': suite}, app={'id': 1})
    items[1]['id'] = 0
    items[2]['conclusion'] = 'failure'
    api = adapters._api({
        f'repos/{adapters.REPO}/actions/runs?': {'workflow_runs': _items([('completed', 'success')])},
        f'repos/{adapters.REPO}/branches/': {
            'protection': {'required_status_checks': {'contexts': ['shared']}}},
        f'repos/{adapters.REPO}/rules/': [],
        f'repos/{adapters.REPO}/commits/{adapters.HEAD}/check-runs': {
            'check_runs': items, 'total_count': total},
    })
    observed = {}
    assert github._pr_verdict(api, adapters.REPO, adapters.HEAD, 'main', adapters.NOW, None,
                              observed=observed) == ('failed', 'checks failed')
    _assert_counts(observed, {'total': 2, 'passed': 1, 'failed': 1, 'running': 0} if total == 3 else None)


def test_required_meter_drops_superseded_run_of_same_workflow():
    github._REQUIRED.clear()
    items = _items([('completed', 'failure'), ('completed', 'success'), ('completed', 'success')])
    for item, suite in zip(items, [10, 11, 20]):
        item.update(name='shared', check_suite={'id': suite}, app={'id': 1})
    items[0]['id'], items[1]['id'], items[2]['id'] = 1, 2, 3
    runs = _items([('completed', 'failure'), ('completed', 'success'), ('completed', 'success')])
    for run, suite, wf in zip(runs, [10, 11, 20], [7, 7, 8]):
        run.update(check_suite_id=suite, workflow_id=wf)
    api = adapters._api({
        f'repos/{adapters.REPO}/actions/runs?': {'workflow_runs': runs},
        f'repos/{adapters.REPO}/branches/': {
            'protection': {'required_status_checks': {'contexts': ['shared']}}},
        f'repos/{adapters.REPO}/rules/': [],
        f'repos/{adapters.REPO}/commits/{adapters.HEAD}/check-runs': {
            'check_runs': items, 'total_count': 3},
    })
    observed = {}
    assert github._pr_verdict(api, adapters.REPO, adapters.HEAD, 'main', adapters.NOW, None,
                              observed=observed) == ('succeeded', 'checks succeeded')
    _assert_counts(observed, {'total': 2, 'passed': 2, 'failed': 0, 'running': 0})


def test_counts_survive_sweep_record_and_session_wait_overlay(kanban_home, clock):
    gh = watch.FakeGitHub()
    expected = {'total': 1, 'passed': 0, 'failed': 0, 'running': 1}
    with kbc.connect_closing() as conn:
        tid = watch.park(conn)
        assert watch.tick(conn, gh, clock, 0) == []
        assert kew.latest_record(conn, tid)['checks'] == expected
        assert watch.derived(conn, tid, clock)['external']['checks'] == expected
        info = _local_wait_info(conn, [tid], now=clock.now + 1)[tid]
        assert info['external']['checks'] == expected
        # An empty/new observation must not retain an old meter.
        clock.set(clock.now + watch.EVERY)
        kew.record_poll(conn, tid, {'job': 'running', 'service': 'ok'},
                        now=clock.now, adapter='github_run', scope=watch.REPO)
        assert 'checks' not in kew.latest_record(conn, tid)
        assert 'checks' not in watch.derived(conn, tid, clock)['external']
