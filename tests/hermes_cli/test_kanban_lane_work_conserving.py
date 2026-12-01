"""Opt-in (kanban.admission.work_conserving) work-conserving lane scheduling: never starve ready work when all other lanes have 0 ready cards.

Explicit hard pauses (paused=true), explicit zero-worker stops (max_workers=0), and daily caps
(cards_per_day / usd_per_day) still hold work. Soft shares and positive max_workers burst when
every other non-paused lane has 0 claimable ready/review cards.
"""
from __future__ import annotations

import copy
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_lanes as lanes
from hermes_cli import kanban_lane_workers as lane_workers
from hermes_cli.kanban_db_dispatch_queries import lane_rows
from tests.hermes_cli import test_kanban_lanes as base

conn = base.conn
configured = base.configured
person = base.person


def test_parse_work_conserving_defaults_false_and_validates_bool():
    pol = lanes.parse({"lanes": {"other": {"share": 10}}})
    assert pol.work_conserving is False
    pol_on = lanes.parse({"lanes": {"other": {"share": 10}}, "work_conserving": True})
    assert pol_on.work_conserving is True
    with pytest.raises(ValueError, match="work_conserving"):
        lanes.parse({"lanes": {"other": {"share": 10}}, "work_conserving": "yes"})


def test_positive_max_workers_bursts_when_all_other_lanes_have_zero_ready(conn, configured):
    mapping = copy.deepcopy(base.LANES)
    mapping["hermes"]["max_workers"] = 1
    mapping["hermes"]["gated"] = False
    configured(mapping, work_conserving=True)
    first = base._ready_in(conn, "hermes", "hermes card 1")
    second = base._ready_in(conn, "hermes", "hermes card 2")
    other = base._ready_in(conn, "babybear", "babybear card 1")

    # Claim first hermes card -> hermes now at max_workers=1.
    assert kb.claim_task(conn, first) is not None
    # While babybear STILL has a ready card, hermes's cap holds second so babybear goes first.
    assert second not in [r["id"] for r in lane_rows(conn, "ready")]
    assert lane_workers.at_capacity(conn, second) is True
    assert kb.claim_task(conn, second) is None

    # Now claim babybear's only ready card -> ALL other non-paused lanes have 0 ready/review cards!
    assert kb.claim_task(conn, other) is not None
    # Work-conserving burst: second MUST now be claimable rather than starving idle worker slots!
    assert second in [r["id"] for r in lane_rows(conn, "ready")]
    assert lane_workers.at_capacity(conn, second) is False
    assert kb.claim_task(conn, second) is not None


def test_default_off_preserves_strict_ceiling_even_when_other_lanes_idle(conn, configured):
    mapping = copy.deepcopy(base.LANES)
    mapping["hermes"]["max_workers"] = 1
    mapping["hermes"]["gated"] = False
    configured(mapping)  # default: hard ceiling
    first = base._ready_in(conn, "hermes", "hermes card 1")
    second = base._ready_in(conn, "hermes", "hermes card 2")

    assert kb.claim_task(conn, first) is not None
    # No other lane has ready work, yet work_conserving=False keeps the strict cap.
    assert second not in [r["id"] for r in lane_rows(conn, "ready")]
    assert kb.claim_task(conn, second) is None


def test_explicit_pause_and_zero_max_workers_never_bypassed_by_work_conservation(conn, configured):
    mapping = copy.deepcopy(base.LANES)
    mapping["hermes"]["paused"] = True
    mapping["hermes"]["gated"] = False
    mapping["babybear"]["max_workers"] = 0
    configured(mapping, work_conserving=True)
    h_tid = base._ready_in(conn, "hermes", "paused hermes card")
    b_tid = base._ready_in(conn, "babybear", "zero cap babybear card")

    ready_ids = [r["id"] for r in lane_rows(conn, "ready")]
    assert h_tid not in ready_ids
    assert b_tid not in ready_ids
    assert kb.claim_task(conn, b_tid) is None


def test_soft_target_share_never_starves_sole_active_lane(conn, configured):
    mapping = copy.deepcopy(base.LANES)
    mapping["hermes"]["share"] = 15
    mapping["hermes"]["gated"] = False
    mapping["babybear"]["share"] = 35
    configured(mapping, work_conserving=True)
    running_ids = [base._ready_in(conn, "hermes", f"run-{i}") for i in range(4)]
    for tid in running_ids:
        assert kb.claim_task(conn, tid) is not None
    queued = [base._ready_in(conn, "hermes", f"ready-{i}") for i in range(3)]
    from hermes_cli.kanban_admission_score import rank
    scored = rank(conn, lane_rows(conn, "ready"))
    ordered_ids = [row["id"] for row, _parts in lanes.order(conn, scored)]
    assert set(queued).issubset(set(ordered_ids))
