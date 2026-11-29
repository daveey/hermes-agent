"""Whole-file isolated kanban_hub_admission_grant_echo controls."""
from __future__ import annotations

from tests.hermes_cli import kanban_hub_admission_grant_echo_support as helpers
from tests.hermes_cli.kanban_hub_admission_grant_echo_support import (
    BOARD,
    LANES,
    ME,
    Rig,
    claim,
    ka,
    kb,
    mm,
    pytest,
    pytestmark,
    sync,
    task_runs,
    time,
)

rig = helpers.rig


def test_rig_round_refreshes_expired_advisory_without_relaxing_prelease_limit(rig):
    """Long echo scenarios model a healthy sampler, not a single startup sample."""
    t = rig.card()
    assert ka.PRELEASE_MAX_AGE_MS == 10_000
    mm.record_hub_cpu_sample({"cpu_busy_pct": 10.0, "cpu_busy_window_ms": 1000,
                              "cpu_busy_sample_end_ms": int(time.time() * 1000) - 11_000}, root=rig.home)
    assert kb.claim_task(rig.conn, t) is None
    assert sync.pop_claim_deferral(t) == "hub_cpu_unknown"
    rig.round()
    assert ka.hub_cpu_advisory(t, conn=rig.conn) is None
    assert kb.claim_task(rig.conn, t)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("kind,regular,priority,pool", [("normal", 6, 3, "regular"), ("urgent", 7, 2, "priority")])
def test_enabled_pools_exclude_only_own_echo_and_preserve_receipt(rig, lane, kind, regular, priority, pool):
    import json

    rig.fill(regular)
    text = (rig.home / "config.yaml").read_text().replace(
        "    cpu_busy_below_pct: 50\n", "    cpu_busy_below_pct: 50\n    priority_slots: 3\n")
    (rig.home / "config.yaml").write_text(text)
    for _ in range(priority):
        marked = rig.card()
        kb.edit_task(rig.conn, marked, admission_class="urgent")
        rig.round()
        assert kb.claim_task(rig.conn, marked), sync.pop_claim_deferral(marked)
    candidate = rig.card(lane)
    kb.edit_task(rig.conn, candidate, admission_class=kind)
    rig.round()
    seen = rig.echo_between_gate_and_txn()
    assert claim(rig.conn, candidate, lane)
    rows = rig.conn.execute("SELECT uid,admission_pool,admission_class,admission_origin FROM task_runs WHERE task_id=?", (candidate,)).fetchall()
    assert len(rows) == 1
    receipt = tuple(rows[0])
    assert receipt[0] == seen["gate"].lease.run_uid
    assert receipt[1:3] == (pool, kind)
    evidence = json.loads(rig.conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='claimed' AND json_extract(payload,'$.hub_admission') IS NOT NULL", (candidate,)).fetchone()[0])["hub_admission"]
    assert evidence["excluded_run_uid"] == receipt[0]
    assert evidence["active_after"] == regular + priority
    assert evidence["active_before"] == regular + priority + 1
    rig.round()
    assert tuple(rig.conn.execute("SELECT uid,admission_pool,admission_class,admission_origin FROM task_runs WHERE task_id=?", (candidate,)).fetchone()) == receipt


def test_frozen_counter_shape_own_lockless_echo_counts_foreign_does_not(rig):
    """The counter semantics F5 measured, through the real function on a real board: own-holder lockless counts,
    foreign-holder lockless does not. The generic counter is deliberately unchanged by the fix."""
    rig.fill(6)
    own, foreign = rig.card(title="own"), rig.card(title="foreign")
    with kb.write_txn(rig.conn):
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 1")
        rig.conn.execute("UPDATE tasks SET status='running', lease_holder=? WHERE id=?", (ME, own))
        rig.conn.execute("UPDATE tasks SET status='running', lease_holder='worker-2' WHERE id=?", (foreign,))
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 0")
    assert mm.active_card_runs() == 7  # own lockless still occupies a slot generically (stale/echo fail-closed)
    with kb.write_txn(rig.conn):
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 1")
        rig.conn.execute("UPDATE tasks SET status='ready', lease_holder=NULL WHERE id=?", (own,))
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 0")
    assert mm.active_card_runs() == 6


def test_pool_census_skips_foreign_lockless_holder_like_the_scalar(rig):
    rig.fill(6)
    foreign = rig.card(title="foreign")
    with kb.write_txn(rig.conn):
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 1")
        rig.conn.execute("UPDATE tasks SET status='running', lease_holder='worker-2' WHERE id=?", (foreign,))
        rig.conn.execute("UPDATE kanban_sync_state SET applying = 0")
    detail = {"pools": {"regular": 0, "priority": 0}}
    assert mm.active_card_runs(detail=detail) == 6
    assert detail["pools"] == {"regular": 6, "priority": 0}


@pytest.mark.parametrize("lane", LANES)
def test_six_locals_plus_this_claims_own_grant_echo_admits_exactly_one_run(rig, lane):
    """RED before the fix: refused ``hub_capacity_full`` (the claim's own unused grant read as the 7th run)."""
    rig.fill(6)
    t = rig.card(lane)
    seen = rig.echo_between_gate_and_txn()
    claimed = claim(rig.conn, t, lane)
    assert "gate" in seen  # the echo really interleaved
    assert sync.pop_claim_deferral(t) is None
    assert claimed is not None and claimed.status == "running"
    runs = task_runs(rig.conn, t)
    assert len(runs) == 1 and runs[0]["status"] == "running" and runs[0]["claim_lock"] is not None
    assert runs[0]["uid"] == seen["gate"].lease.run_uid and runs[0]["id"] == claimed.current_run_id
    assert mm.active_card_runs() == 7
    ev = kb._latest_event(rig.conn, t, "claimed", claimed.current_run_id)
    payload = kb._json_dict(ev["payload"])
    assert payload.get("hub_cpu") and (payload.get("source_status") == "review") == (lane == "review")
    assert payload["hub_admission"] == {"active_before": 7, "active_after": 6,
                                        "excluded_run_uid": seen["gate"].lease.run_uid}
    assert rig.svc.board(BOARD)["leases"][t]["run_uid"] == seen["gate"].lease.run_uid  # grant kept, not released
    # The next claim (8th) is refused: the admitted run now holds a real lock and counts.
    t8 = rig.card(lane, title="eighth")
    assert claim(rig.conn, t8, lane) is None
    assert sync.pop_claim_deferral(t8) == "hub_capacity_full"


@pytest.mark.parametrize("lane", LANES)
def test_cas_adopts_this_claims_own_echo_with_room_under_the_cap(tmp_path, monkeypatch, lane):
    """RED before the fix even with the cap out of the way: the echoed ``running`` status made the CAS lose."""
    r = Rig(tmp_path, monkeypatch, cap=50)
    try:
        t = r.card(lane)
        r.echo_between_gate_and_txn()
        claimed = claim(r.conn, t, lane)
        assert claimed is not None
        assert len(task_runs(r.conn, t)) == 1
    finally:
        r.close()


@pytest.mark.parametrize("lane", LANES)
def test_seven_real_locals_still_refuse_even_with_own_echo(rig, lane):
    rig.fill(7)
    t = rig.card(lane)
    rig.echo_between_gate_and_txn()
    assert claim(rig.conn, t, lane) is None
    assert sync.pop_claim_deferral(t) == "hub_capacity_full"
    assert task_runs(rig.conn, t)[0]["claim_lock"] is None  # only the echo placeholder; no local run started
    assert rig.svc.board(BOARD)["leases"].get(t) is None  # the unused grant was released


@pytest.mark.parametrize("lane", LANES)
def test_prior_unrelated_own_echo_is_still_counted(rig, lane):
    """Only THIS claim's grant is excluded: another card's own-holder lockless row (a stale echo) still counts."""
    rig.fill(5)
    other = rig.card(title="other-echo")
    # Another card's grant to this gateway, echoed but never started locally (e.g. an in-flight claim elsewhere).
    state = sync._state(rig.conn)
    assert sync._client().acquire(board_id=state["board_id"], task_uid=other, run_uid=sync.uuid7(),
                                  gateway_id=ME, ttl_s=900).granted
    rig.round()
    assert rig.row(other)["status"] == "running" and rig.row(other)["claim_lock"] is None
    assert mm.active_card_runs() == 6
    t = rig.card(lane)
    rig.echo_between_gate_and_txn()
    # 5 locals + other echo + own echo = 7; excluding only own leaves 6 -> admitted.
    assert claim(rig.conn, t, lane) is not None
    assert mm.active_card_runs() == 7
    t2 = rig.card(lane, title="next")
    rig.echo_between_gate_and_txn()
    assert claim(rig.conn, t2, lane) is None  # 5 + other + t + own echo(excluded) = 7
    assert sync.pop_claim_deferral(t2) == "hub_capacity_full"
