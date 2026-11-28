"""Deadline guards do not add polling or revive stale/settled evidence. [daveey]"""
from copy import deepcopy
from datetime import datetime, UTC
import math

import pytest

from hermes_session_state_deadlines import panel_deadlines
from hermes_session_state_panel_helpers import key, wait_info, decision_text

NOW = 1800000000.0


def fixture():
    row = {'id': 'work', 'gateway': 'local', 'profile': 'default', 'board': 'default',
           'status': 'running', 'activity_at': NOW - 1199}
    view = {'section': 'running'}
    bundle = {'tasks': [row], 'closure': [], 'requests': [], 'cards': {}}
    panel = {'classified': {key(row): view}}
    return bundle, panel, row, view


@pytest.mark.parametrize('field', ['stale', 'partial_source_unknown', 'resolution'])
def test_untrusted_or_resolved_rows_do_not_arm_semantic_timers(field):
    bundle, panel, row, _view = fixture()
    row[field] = True
    assert panel_deadlines(bundle, panel, NOW) == []


def test_quiet_and_stuck_boundaries_and_review_control():
    bundle, panel, row, view = fixture()
    assert panel_deadlines(bundle, panel, NOW) == [NOW + 1, NOW + 6001]
    assert panel_deadlines(bundle, panel, NOW + 1) == [NOW + 6001]
    row['status'] = 'review'
    assert panel_deadlines(bundle, panel, NOW) == [NOW + 1]
    view['section'] = 'waiting'
    assert panel_deadlines(bundle, panel, NOW) == []
    view['section'] = 'running'
    row['activity_at'] = 0
    assert panel_deadlines(bundle, panel, NOW) == []


def test_clock_equality_strict_overdue_and_inclusive_warning():
    stamp = datetime.fromtimestamp(NOW, UTC).strftime('%Y-%m-%d %H:%M UTC')
    row = {'wait': {'waiting_on': 'the clock until ' + stamp}}
    on_time = wait_info(row, NOW, wire=True)
    assert 'left' in on_time['text']
    assert on_time['next_change_at'] == math.nextafter(NOW, math.inf)
    late = wait_info(row, on_time['next_change_at'], wire=True)
    assert 'overdue' in late['text'] and '⚠' not in late['text']
    assert late['next_change_at'] == NOW + 1800
    warned = wait_info(row, NOW + 1800, wire=True)
    assert '⚠' in warned['text'] and warned['next_change_at'] is None


@pytest.mark.parametrize('change', [
    {'state': 'withdrawn'}, {'delivery': {'state': 'delivering'}},
    {'resolution': {}}, {'resolution': {'recordedAt': 'invalid'}},
])
def test_nonpending_or_undated_answer_has_no_timer(change):
    bundle, panel, _row, _view = fixture()
    bundle['tasks'] = []
    request = {'state': 'open', 'resolution': {'recordedAt': datetime.fromtimestamp(NOW, UTC).isoformat()}}
    request.update(change)
    bundle['requests'] = [request]
    assert panel_deadlines(bundle, panel, NOW) == []


def test_recorded_boundary_is_strict_and_pure():
    bundle, panel, _row, _view = fixture()
    bundle['tasks'] = []
    request = {'state': 'open', 'resolution': {'recordedAt': datetime.fromtimestamp(NOW, UTC).isoformat()}}
    bundle['requests'] = [request]
    original = deepcopy(bundle)
    due, = panel_deadlines(bundle, panel, NOW)
    assert due == math.nextafter(NOW + 900, math.inf)
    assert 'delivers when' in decision_text(request, NOW + 900, wire=True)
    assert 'not delivered yet' in decision_text(request, due, wire=True)
    assert panel_deadlines(bundle, panel, due) == []
    assert bundle == original
