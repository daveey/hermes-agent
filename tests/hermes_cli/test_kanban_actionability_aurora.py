"""`hermes kanban stranded` on the Aurora Control Plane board: complete census or loud refusal. [daveey]"""
from __future__ import annotations

import argparse
import json
import os
import sys
import types
from collections import Counter

import pytest

from hermes_cli import kanban_actionability_aurora as aurora
from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_containment_actor as support

board = support.board
NOW = 1_796_000_000  # 2026-11-30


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


def stranded_args(*extra):
    from hermes_cli.kanban_parser import build_parser
    parser = build_parser(argparse.ArgumentParser().add_subparsers())
    return parser.parse_args(['--board', 'default', 'stranded', '--json', *extra])


def forbid_sqlite(monkeypatch):
    from hermes_cli import kanban_actionability_cli as cli
    monkeypatch.setattr(kb, 'kanban_db_path', lambda *a, **k: pytest.fail('Aurora report opened legacy SQLite'))
    monkeypatch.setattr(cli, 'report', lambda *a, **k: pytest.fail('Aurora report ran the SQLite projection'))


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


def test_cli_reads_aurora_through_kanban_command(adapter, monkeypatch, capsys):
    from hermes_cli.kanban import kanban_command
    client = FakeClient([card('t_a', 'todo'), card('t_b', 'blocked', blocking_question='why?')])
    monkeypatch.setattr(aurora, 'client_if_enabled', lambda: client)
    forbid_sqlite(monkeypatch)
    monkeypatch.setattr(kb, 'init_db', lambda: pytest.fail('read-only report initialized the board'))
    assert kanban_command(stranded_args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['source'] == 'aurora' and result['scanned_count'] == 2 and result['has_more'] is False


@pytest.mark.parametrize('failure', [FakeHTTPError(None, 'connection refused'), FakeHTTPError(503)])
def test_cli_aurora_failure_is_loud_and_never_reads_sqlite(adapter, monkeypatch, capsys, failure):
    from hermes_cli.kanban import kanban_command
    monkeypatch.setattr(aurora, 'client_if_enabled', lambda: FakeClient([], fail=failure))
    forbid_sqlite(monkeypatch)
    assert kanban_command(stranded_args()) == 2
    out = capsys.readouterr()
    assert out.out == ''
    assert 'refusing to report the non-canonical SQLite board' in out.err


def test_cli_empty_aurora_listing_cannot_produce_a_zero(adapter, monkeypatch, capsys):
    """The QA failure: a listing that returns nothing while Aurora holds open cards must not report 0."""
    from hermes_cli.kanban import kanban_command
    client = FakeClient([], metrics={'cards_by_status': {'todo': 82, 'running': 28}})
    monkeypatch.setattr(aurora, 'client_if_enabled', lambda: client)
    forbid_sqlite(monkeypatch)
    assert kanban_command(stranded_args()) == 2
    out = capsys.readouterr()
    assert out.out == '' and 'did not converge' in out.err


def test_cli_enabled_with_legacy_board_rows_still_reads_aurora(adapter, board, monkeypatch, capsys):
    """A stale legacy board on the same host never contributes rows once Aurora is enabled."""
    from hermes_cli.kanban import kanban_command
    kb.create_task(board, title='stale legacy card', assignee='default')
    client = FakeClient([card('t_aurora', 'todo')])
    monkeypatch.setattr(aurora, 'client_if_enabled', lambda: client)
    assert kanban_command(stranded_args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert [r['task_id'] for r in result['rows']] == ['t_aurora']


@pytest.fixture
def board_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    return tmp_path


def test_disabled_flag_keeps_legacy_sqlite_report(board, monkeypatch, capsys):
    import os
    from pathlib import Path
    from hermes_cli.kanban import kanban_command
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '0')
    (Path(os.environ['HERMES_HOME']) / 'aurora-cp.env').write_text('HERMES_CP_API_TOKEN=x\n')
    tid = kb.create_task(board, title='legacy card', assignee='default')
    assert aurora.client_if_enabled() is None
    assert kanban_command(stranded_args()) == 0
    result = json.loads(capsys.readouterr().out)
    assert 'source' not in result and [r['task_id'] for r in result['rows']] == [tid]


def test_unconfigured_host_without_adapter_keeps_sqlite(board_home, monkeypatch):
    monkeypatch.setitem(sys.modules, 'hermes_cli.aurora_kanban', None)
    assert aurora.signalled() is False
    assert aurora.client_if_enabled() is None


@pytest.mark.parametrize('how', ['env', 'file'])
def test_configured_host_without_adapter_refuses(board_home, monkeypatch, capsys, how):
    from hermes_cli.kanban import kanban_command
    monkeypatch.setitem(sys.modules, 'hermes_cli.aurora_kanban', None)  # import raises ImportError
    if how == 'env':
        monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
    else:
        (board_home / 'aurora-cp.env').write_text('HERMES_CONTROL_PLANE_TOKEN=x\n')
    forbid_sqlite(monkeypatch)
    assert kanban_command(stranded_args()) == 2
    assert 'adapter is unavailable' in capsys.readouterr().err


@pytest.mark.parametrize('content, expected', [
    ('HERMES_AURORA_KANBAN=0\nHERMES_CP_API_TOKEN=x\n', False),
    ("HERMES_AURORA_KANBAN='1'\n", True),
    ('HERMES_CP_API_TOKEN=x\n', True),
    ('HERMES_CONTROL_PLANE_TOKEN="x"\n', True),
    ('HERMES_AURORA_CP_TOKEN=x\n', True),
    ('HERMES_AURORA_KANBAN=\nHERMES_CP_API_TOKEN=x\n', True),
    ('HERMES_AURORA_PRIMARY=yes\n', True),
    # The adapter's is_enabled() leaves these on SQLite, so stranded must agree (review nit on PR #4920).
    ('HERMES_AURORA_CP_URL=http://cp.test:8780\n', False),
    ('HERMES_CP_API_TOKEN=\n', False),
    ('HERMES_AURORA_PRIMARY=0\nHERMES_AURORA_CP_URL=http://cp.test\n', False),
    ('# HERMES_CP_API_TOKEN=x\n', False),
    ('', False),
])
def test_env_file_selection(board_home, content, expected):
    (board_home / 'aurora-cp.env').write_text(content)
    assert aurora.signalled() is expected


def test_primary_env_flag_signals_aurora(board_home, monkeypatch):
    monkeypatch.setenv('HERMES_AURORA_PRIMARY', 'on')
    assert aurora.signalled() is True
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '0')
    assert aurora.signalled() is False  # explicit opt-out still wins, as in the adapter


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads a mode-000 file')
def test_unreadable_env_file_refuses_rather_than_reads_sqlite(board_home):
    path = board_home / 'aurora-cp.env'
    path.write_text('HERMES_AURORA_CP_URL=http://cp.test\n')
    path.chmod(0)
    try:
        assert aurora.signalled() is True
    finally:
        path.chmod(0o600)


def _broken_adapter(monkeypatch, exc):
    import hermes_cli

    class Finder:
        @staticmethod
        def find_spec(name, path=None, target=None):
            if name == 'hermes_cli.aurora_kanban':
                raise exc

    monkeypatch.delitem(sys.modules, 'hermes_cli.aurora_kanban', raising=False)
    monkeypatch.delattr(hermes_cli, 'aurora_kanban', raising=False)
    monkeypatch.setattr(sys, 'meta_path', [Finder(), *sys.meta_path])


@pytest.mark.parametrize('exc', [SyntaxError('half-written overlay'), NameError('x')])
def test_broken_adapter_import_refuses_through_cli(board_home, monkeypatch, capsys, exc):
    from hermes_cli.kanban import kanban_command
    _broken_adapter(monkeypatch, exc)
    forbid_sqlite(monkeypatch)
    assert kanban_command(stranded_args()) == 2
    out = capsys.readouterr()
    assert out.out == '' and 'adapter failed to load' in out.err


def test_adapter_client_construction_failure_refuses(adapter, monkeypatch, capsys):
    from hermes_cli.kanban import kanban_command

    def boom():
        raise ValueError('bad control-plane URL')
    adapter.AuroraKanbanClient = boom
    forbid_sqlite(monkeypatch)
    assert kanban_command(stranded_args()) == 2
    out = capsys.readouterr()
    assert out.out == '' and 'could not build a client' in out.err


def test_adapter_disabled_and_not_signalled_keeps_sqlite(adapter, board_home, monkeypatch):
    adapter.is_enabled = lambda: False
    assert aurora.client_if_enabled() is None


def test_scheduled_until_in_reason_ignores_trailing_punctuation(adapter):
    reason = 'SCHEDULED_UNTIL=2027-01-07T00:00:00Z: Disposed pending the next train'
    client = FakeClient([card('t_s', 'scheduled', metadata={'schedule_reason': reason})])
    row = aurora.report(client, now=NOW)['rows'][0]
    wake = aurora._epoch('2027-01-07T00:00:00Z')
    assert wake and row['escalation']['at'] == wake + 600
    assert 'scheduled_wake_missing' not in row['violations']


def test_census_refuses_when_metrics_move_between_reads(adapter):
    """Listed matches only one side of the census each time: both before and after must equal it."""
    cards = [card('t_a', 'todo')]
    moved = {'cards_by_status': {'todo': 2}}
    same = {'cards_by_status': {'todo': 1}}
    for seq in ([moved, same] * 3, [same, moved] * 3):
        with pytest.raises(aurora.AuroraCensusError, match='did not converge'):
            aurora.census(FakeClient(cards, metrics_seq=seq))


def test_census_converges_after_a_transient_mismatch(adapter):
    cards = [card('t_a', 'todo')]
    seq = [{'cards_by_status': {'todo': 2}}, {'cards_by_status': {'todo': 1}}, {'cards_by_status': {'todo': 1}}]
    client = FakeClient(cards, metrics_seq=seq)
    listed, counts = aurora.census(client)
    assert set(listed) == {'t_a'} and counts == Counter({'todo': 1})
    assert client.calls.count('metrics') == 4  # one failed attempt, then a converged one


def test_census_refuses_a_card_from_another_lane(adapter):
    class LeakyLane(FakeClient):
        def list_cards(self, *, status=None, lane=None, include_terminal=False, limit=500):
            return [c for c in self.cards.values() if c['status'] == status]
    client = LeakyLane([card('t_a', 'todo', lane='babybear')],
                       metrics={'open_cards_by_lane': [{'lane': 'askeve', 'status': 'todo', 'count': 1}]})
    with pytest.raises(aurora.AuroraCensusError, match="from lane 'babybear'"):
        aurora.census(client, lane='askeve')


def test_lane_census_counts_only_that_lane(adapter):
    client = FakeClient([card('t_a', 'todo', lane='askeve'), card('t_b', 'todo')],
                        metrics={'open_cards_by_lane': [{'lane': 'askeve', 'status': 'todo', 'count': 1},
                                                        {'lane': 'default', 'status': 'todo', 'count': 1}]})
    result = aurora.report(client, lane='askeve', now=NOW)
    assert result['board'] == 'askeve' and [r['task_id'] for r in result['rows']] == ['t_a']


def test_wake_check_maps_to_condition_probe(adapter):
    meta = {'scheduled_until': '2027-01-01T00:00:00Z', 'wake_check': 'gh pr checks 42', 'schedule_reason': 'CI'}
    row = aurora.report(FakeClient([card('t_p', 'scheduled', metadata=meta)]), now=NOW)['rows'][0]
    assert row['blocker']['trigger'] == 'Recorded condition probe succeeds: gh pr checks 42'


def test_summary_blocker_is_unknown_without_a_recorded_blocker(adapter):
    row = aurora.report(FakeClient([card('t_t', 'triage')]), now=NOW)['rows'][0]
    assert row['blocker'] is None and row['action'] != 'execute_current_scope'
    assert row['summary']['blocker'] == 'UNKNOWN'


def test_record_actionability_under_aurora_never_opens_legacy_board(adapter, board_home, monkeypatch, capsys,
                                                                      tmp_path):
    from hermes_cli import kanban_actionability_recovery_cli as rec
    monkeypatch.setattr(aurora, 'client_if_enabled', lambda: object())
    monkeypatch.setattr(rec, '_connection', lambda: pytest.fail('Aurora request opened the legacy board'))
    args = argparse.Namespace(operation='preview', request_file=str(tmp_path / 'missing.json'))
    assert rec.command(args) == 1
    assert 'record-actionability' in capsys.readouterr().err


def test_record_actionability_refuses_when_adapter_missing(board_home, monkeypatch, capsys, tmp_path):
    from hermes_cli import kanban_actionability_recovery_cli as rec
    monkeypatch.setitem(sys.modules, 'hermes_cli.aurora_kanban', None)
    monkeypatch.setenv('HERMES_AURORA_KANBAN', '1')
    monkeypatch.setattr(rec, '_connection', lambda: pytest.fail('refusal opened the legacy board'))
    args = argparse.Namespace(operation='preview', request_file=str(tmp_path / 'missing.json'))
    assert rec.command(args) == 2
    assert 'adapter is unavailable' in capsys.readouterr().err
