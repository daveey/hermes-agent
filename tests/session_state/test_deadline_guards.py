"""Each deadline guard withholds its own timer; none borrows another's evidence. [daveey]"""
import math
from datetime import datetime, UTC

import pytest

from hermes_session_state_deadlines import panel_deadlines
from hermes_session_state_panel_helpers import key

NOW = 1800000000.0


def fixture(view, **fields):
    row = {'id': 'work', 'gateway': 'local', 'profile': 'default', 'board': 'default',
           'status': 'scheduled', 'synced_at': NOW, **fields}
    bundle = {'tasks': [row], 'closure': [], 'requests': [], 'cards': {}, 'computed_at': NOW}
    return bundle, {'classified': {key(row): view}}


def test_clock_text_arms_a_timer_only_for_a_classified_clock_wait():
    stamp = datetime.fromtimestamp(NOW + 3600, UTC).strftime('%Y-%m-%d %H:%M UTC')
    wait = {'waiting_on': 'the clock until ' + stamp}
    bundle, panel = fixture({'section': 'waiting', 'wait_kind': 'clock'}, wait=wait)
    assert panel_deadlines(bundle, panel, NOW)
    bundle, panel = fixture({'section': 'needs_you'}, wait=wait)
    assert panel_deadlines(bundle, panel, NOW) == []


@pytest.mark.parametrize('diagnostic, expected', [
    ({'freshness': 'current', 'valid_until': NOW + 5}, [NOW + 5]),
    ({'freshness': 'expired', 'valid_until': NOW + 5}, []),
    ({'freshness': 'current', 'valid_until': math.inf}, []),
])
def test_only_a_current_finite_diagnostic_expiry_is_scheduled(diagnostic, expected):
    bundle, panel = fixture({'section': 'waiting', 'non_running_reason': diagnostic})
    assert panel_deadlines(bundle, panel, NOW) == expected


def test_source_stale_boundary_belongs_to_parked_rows_only():
    bundle, panel = fixture({'section': 'waiting', 'reason': 'source-stale'})
    assert panel_deadlines(bundle, panel, NOW) == []


@pytest.mark.parametrize('kind, extra', [('agent', []), ('ci', [math.nextafter(NOW + 360, math.inf)])])
def test_only_delivery_waits_get_the_historical_colour_boundary(kind, extra):
    bundle, panel = fixture({'section': 'waiting', 'parked': True, 'wait_kind': kind})
    assert panel_deadlines(bundle, panel, NOW) == [math.nextafter(NOW + 60, math.inf), *extra]


def test_missing_progress_or_review_time_is_not_the_epoch():
    bundle, panel = fixture({'section': 'running'}, status='running')
    assert panel_deadlines(bundle, panel, 0.0) == []
    bundle, panel = fixture({'section': 'waiting'}, status='triage',
                            events=[{'kind': 'spend_review_escalated', 'created_at': 'unknown'}])
    assert panel_deadlines(bundle, panel, 0.0) == []


def test_undated_recorded_answer_is_not_the_epoch():
    bundle, panel = fixture({'section': 'waiting'})
    bundle['tasks'] = []
    bundle['requests'] = [{'state': 'open', 'resolution': {'recordedAt': 'invalid'}}]
    assert panel_deadlines(bundle, panel, 0.0) == []


def test_run_start_is_progress_until_the_first_activity():
    bundle, panel = fixture({'section': 'running'}, status='running', current_run_started_at=NOW - 10)
    assert panel_deadlines(bundle, panel, NOW) == [NOW - 10 + 1200, NOW - 10 + 7200]


@pytest.mark.parametrize('kind, expected', [
    ('spend_review_started', []), ('spend_review_escalated', [NOW - 10 + 1800])])
def test_only_an_escalated_spend_review_arms_the_escalation_timer(kind, expected):
    bundle, panel = fixture({'section': 'waiting'}, status='triage',
                            events=[{'kind': kind, 'created_at': NOW - 10}])
    assert panel_deadlines(bundle, panel, NOW) == expected
