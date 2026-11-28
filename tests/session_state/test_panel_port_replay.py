"""Public P0 producer captures replay through the core-owned panel stages.

Inputs captured from real collect_parts -> Feed.compute at a fixed clock. This
pins the port before intentionally reconciling v1 header/row disagreements.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from hermes_session_state_panel import reduce_panel

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/session-state-v2/panel-inputs.json'
CASES = json.loads(FIXTURE.read_text())


@pytest.mark.parametrize('case', CASES, ids=lambda c: c['scenario'])
def test_real_p0_feed_parity(case):
    inputs = deepcopy(case['bundle'])
    actual = reduce_panel(inputs, now=inputs['computed_at'], wire=True)
    expected = deepcopy(case['expected'])
    if case['scenario'] == 'stale_replica':
        # Intentional P0 disagreement: the skill requires stale running rows
        # and their pips to stay agent-blue, without live execution authority.
        # Keep the historical capture immutable; allow only these two fields.
        expected['sections']['waiting'][0]['last_wait_kind'] = 'agent'
        expected['header']['pips'][0]['last_wait_kind'] = 'agent'
        expected.pop('revision')
        expected['revision'] = hashlib.sha256(json.dumps(
            expected, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    assert actual == expected
    assert inputs == case['bundle']
