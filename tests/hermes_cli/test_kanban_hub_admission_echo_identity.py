"""Whole-file isolated kanban_hub_admission_echo_identity controls."""
from __future__ import annotations

from tests.hermes_cli import kanban_hub_admission_grant_echo_support as helpers
from tests.hermes_cli.kanban_hub_admission_grant_echo_support import (
    BOARD,
    LANES,
    MISMATCHES,
    _mutate,
    claim,
    mm,
    pytest,
    pytestmark,
    sync,
    task_runs,
)

rig = helpers.rig


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("case", sorted(MISMATCHES))
def test_any_identity_mismatch_fails_closed(rig, lane, case):
    """Exclusion needs EVERY predicate: own holder, live lease, the granted run uid as the current run, no lock."""
    sql, kind = MISMATCHES[case]
    rig.fill(6)
    t = rig.card(lane)
    rig.echo_between_gate_and_txn(lambda conn, tid, gate: _mutate(conn, sql, (tid,)))
    assert claim(rig.conn, t, lane) is None
    reason = sync.pop_claim_deferral(t)
    if kind in ("foreign", "not_counted"):
        # Not counted (6/7), so the cap is not the refusal; the CAS still refuses a row it cannot prove is ours.
        assert reason is None
    else:
        assert reason == "hub_capacity_full"
    assert rig.row(t)["claim_lock"] in (None, "someone:1") and len(task_runs(rig.conn, t)) <= 1  # nothing started
    assert rig.svc.board(BOARD)["leases"].get(t) is None


@pytest.mark.parametrize("lane", LANES)
def test_consumed_gate_excludes_nothing(rig, lane, monkeypatch):
    rig.fill(6)
    t = rig.card(lane)

    def consume(conn, tid, gate):
        gate.consumed = True
    rig.echo_between_gate_and_txn(consume)
    assert claim(rig.conn, t, lane) is None
    assert sync.pop_claim_deferral(t) == "hub_capacity_full"


def test_exclusion_is_bound_to_the_claiming_board_identity(rig, tmp_path, monkeypatch):
    """A matching row on ANOTHER board file (same task id, same holder, same run uid) is never excluded: the
    exclusion names the claim connection's (st_dev, st_ino)."""
    rig.fill(6)
    t = rig.card()
    seen = rig.echo_between_gate_and_txn()
    real = mm.active_card_runs
    calls = []

    def wrong_board(exclude=None, detail=None):
        calls.append(exclude)
        return real(exclude=None if exclude is None else exclude._replace(db_identity=(0, 0)), detail=detail)
    monkeypatch.setattr(mm, "active_card_runs", wrong_board)
    assert claim(rig.conn, t, "ready") is None
    assert sync.pop_claim_deferral(t) == "hub_capacity_full"
    assert calls and calls[0] is not None and calls[0].run_uid == seen["gate"].lease.run_uid
