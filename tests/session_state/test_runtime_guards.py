"""Runtime settlement, process titles and execution-expiry timer guards. [daveey]"""
import pytest

from hermes_session_state_reducer import _next_change
from hermes_session_state_runtime import _processes, settle_runtime

NOW = 1_000_000.0


def test_runtime_row_without_evidence_settles_as_unknown():
    panel = {'sections': {'running': [{'id': 'proc', 'kind': 'process'}],
                          'waiting': [{'id': 'child', 'kind': 'subagent', 'evidence_state': 'current'}]}}
    settled = settle_runtime({'processes': [], 'subagents': []}, panel)
    assert settled['processes'] == [{'id': 'process:proc', 'at': 0, 'state': 'unknown'}]
    assert settled['subagents'] == [{'id': 'subagent:child', 'at': 0, 'state': 'current'}]


@pytest.mark.parametrize('details, title', [
    ([], 'Background process'),
    ([{'id': 'proc', 'command': ''}], 'Background process'),
    ([{'id': 'proc', 'command': 'inspect source'}], 'inspect source'),
])
def test_process_row_title_falls_back_to_a_generic_label(db, monkeypatch, details, title):
    from hermes_cli import process_session_activity as psa

    def annotate(rows):
        rows[0]['background_processes'] = details
        rows[0]['execution_observations'] = [
            {'identity': {'kind': 'process', 'work_id': 'proc', 'gateway': 'local', 'profile': 'default'}},
            {'identity': {'kind': 'process', 'work_id': 'foreign'}},
            # A missing work id never reaches the id fallback: it matches no owned process.
            {'identity': {'kind': 'process'}},
            {'identity': {'kind': 'subagent', 'work_id': 'proc'}}]

    monkeypatch.setattr(psa, 'annotate_background_activity', annotate)
    parts = {'ids': ['chat'], 'identity': {'gateway': 'local', 'profile': 'default'},
             'processes': [{'id': 'process:proc', 'state': 'running'}]}
    rows = _processes(db, parts)
    assert [(r['id'], r['title']) for r in rows] == [('proc', title)]


def test_rows_without_execution_observations_arm_no_expiry():
    assert _next_change({}, [{'id': 'card'}, {'id': 'other', 'execution_observations': None}], NOW) is None


@pytest.mark.parametrize('state, armed', [
    ('running', True), ('waiting', True), ('unknown', True), ('succeeded', False), ('failed', False)])
def test_only_live_or_unknown_execution_arms_its_expiry(monkeypatch, state, armed):
    from hermes_cli import execution_observations

    monkeypatch.setattr(execution_observations, 'project', lambda observation, now: {
        'state': state, 'age_seconds': 1, 'valid_until': NOW + 50})
    rows = [{'id': 'proc', 'execution_observations': [{'observed_at': NOW}]}]
    assert _next_change({}, rows, NOW) == (NOW + 50 if armed else None)
