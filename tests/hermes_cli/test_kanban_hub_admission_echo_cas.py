"""Whole-file isolated kanban_hub_admission_echo_cas controls."""
from __future__ import annotations

from tests.hermes_cli import kanban_hub_admission_grant_echo_support as helpers
from tests.hermes_cli.kanban_hub_admission_grant_echo_support import (
    LANES,
    ME,
    _Gate,
    claim,
    ge,
    ka,
    kb,
    kbc,
    locked,
    mm,
    pytest,
    pytestmark,
    sqlite3,
    sync,
    task_runs,
    threading,
)

rig = helpers.rig


def test_replayed_grant_echo_after_release_is_not_adopted(rig):
    """A refused claim releases its grant; the Board's release echo makes the card ready again. A later claim
    gets a NEW grant/run uid: the old run row is never adopted and exactly one run row is live."""
    rig.fill(7)
    t = rig.card()
    rig.echo_between_gate_and_txn()
    assert claim(rig.conn, t, "ready") is None
    rig.round()  # release echo
    assert rig.row(t)["status"] == "ready"
    done = kb.list_tasks(rig.conn, status="running")[0].id
    assert kb.complete_task(rig.conn, done, result="ok")
    rig.round()
    seen = rig.echo_between_gate_and_txn()
    claimed = kb.claim_task(rig.conn, t)
    assert claimed is not None
    live = [r for r in task_runs(rig.conn, t) if r["status"] == "running"]
    assert len(live) == 1 and live[0]["uid"] == seen["gate"].lease.run_uid


def test_echo_after_the_transaction_keeps_one_run(rig):
    """Echo-after-transaction schedule: no echo before the CAS (normal path), the echo then lands on the claimed row
    and must neither fork the run nor change the count."""
    rig.fill(6)
    t = rig.card()
    claimed = kb.claim_task(rig.conn, t)
    assert claimed is not None
    rig.round()
    assert len(task_runs(rig.conn, t)) == 1
    assert mm.active_card_runs() == 7


def test_two_simultaneous_claimers_at_six_admit_at_most_one(rig, tmp_path):
    """Both grants echoed before either transaction; two real claimers on separate connections race the gate."""
    rig.fill(6)
    a, b = rig.card(title="a"), rig.card(title="b")
    gates = {}
    barrier = threading.Barrier(2)
    real = sync.claim_gate
    pulled = threading.Event()
    lock = threading.Lock()

    def gate_then_wait(conn, task_id, expires, lane="ready"):
        gate = real(conn, task_id, expires, lane)
        gates[task_id] = gate
        barrier.wait(timeout=10)
        with lock:
            if not pulled.is_set():
                rig.round()  # one pull applies both grants' echoes
                pulled.set()
        return gate
    rig.mp.setattr(sync, "claim_gate", gate_then_wait)
    results = {}

    def go(t):
        c = kbc.connect(rig.home / "kanban.db")
        try:
            results[t] = kb.claim_task(c, t)
        finally:
            c.close()
    threads = [threading.Thread(target=go, args=(t,)) for t in (a, b)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    admitted = [t for t, v in results.items() if v is not None]
    assert len(admitted) <= 1
    rig.round()  # the refused claimer's release echo
    locked_count = rig.conn.execute("SELECT count(*) FROM tasks WHERE status='running' AND claim_lock IS NOT NULL"
                                    ).fetchone()[0]
    assert locked_count <= 7


def test_unreadable_other_board_still_refuses(rig, monkeypatch):
    rig.fill(6)
    t = rig.card()
    rig.echo_between_gate_and_txn()
    from hermes_cli import kanban_db_boards
    bad = rig.home / "kanban" / "boards" / "broken" / "kanban.db"
    monkeypatch.setattr(kanban_db_boards, "named_board_db_files", lambda: [("broken", bad)])
    assert claim(rig.conn, t, "ready") is None
    assert sync.pop_claim_deferral(t) == "hub_capacity_full"


def test_db_identity_of_a_connection_matches_the_counter_identity(rig):
    import os
    st = os.stat(rig.home / "kanban.db")
    assert ge.connection_db_identity(rig.conn) == (st.st_dev, st.st_ino)
    mem = sqlite3.connect(":memory:")
    try:
        assert ge.connection_db_identity(mem) is None
    finally:
        mem.close()


def test_own_grant_echo_requires_every_identity_predicate(rig, tmp_path):
    """With the echo really applied (inside the claim's own txn), the real gate proves it; each changed field fails
    closed. Then the counter's own re-check: identity/gateway mismatch excludes nothing, a moved row is unknown."""
    rig.fill(6)
    t = rig.card()
    got = {}

    def probe(conn, tid, gate):
        echo = ge.own_grant_echo(conn, tid, gate)
        got["echo"] = echo
        lease = gate.lease
        variants = {
            "consumed": _Gate(gate, consumed=True),
            "no_lease": _Gate(gate, lease=None),
            "denied": _Gate(gate, lease=lease.__class__(granted=False, run_uid=lease.run_uid)),
            "empty_run_uid": _Gate(gate, lease=lease.__class__(granted=True, run_uid="", expires_ms=lease.expires_ms)),
            "other_run_uid": _Gate(gate, lease=lease.__class__(granted=True, run_uid="x", expires_ms=lease.expires_ms)),
            "other_gateway": _Gate(gate, ids=(gate._ids[0], "worker-2", gate._ids[2])),
            "other_task": _Gate(gate, ids=(gate._ids[0], gate._ids[1], "t_other")),
            "no_ids": _Gate(gate, ids=None),
        }
        got["variants"] = {k: ge.own_grant_echo(conn, tid, g) for k, g in variants.items()}
        got["other_task_id"] = ge.own_grant_echo(conn, "t_other", gate)
        mem = sqlite3.connect(":memory:")
        try:
            got["identity_none"] = ge.connection_db_identity(mem)
        finally:
            mem.close()
        # The counter, re-proving on its own read connection.
        got["count_plain"] = mm.active_card_runs()
        detail = {}
        got["count_excl"] = mm.active_card_runs(exclude=echo, detail=detail)
        got["detail"] = detail
        got["count_other_board"] = mm.active_card_runs(exclude=echo._replace(db_identity=(0, 0)))
        got["count_other_gw"] = mm.active_card_runs(exclude=echo._replace(gateway_id="worker-2"))
        got["count_moved"] = mm.active_card_runs(exclude=echo._replace(run_id=echo.run_id + 999))
        real_identity = ge.connection_db_identity
        ge.connection_db_identity = lambda c: None
        try:
            got["identity_unknown"] = ge.own_grant_echo(conn, tid, gate)
        finally:
            ge.connection_db_identity = real_identity
        sync.set_mode(conn, "off")
        got["off_mode"] = ge.own_grant_echo(conn, tid, gate)
        sync.set_mode(conn, "primary")
        raise RuntimeError("stop before the claim txn")

    rig.echo_between_gate_and_txn(probe)
    with pytest.raises(RuntimeError):
        kb.claim_task(rig.conn, t)
    assert got["echo"] is not None and got["echo"].task_id == t and got["echo"].gateway_id == ME
    assert got["variants"] == {k: None for k in got["variants"]}
    assert got["other_task_id"] is None and got["identity_none"] is None and got["off_mode"] is None
    assert got["identity_unknown"] is None
    assert (got["count_plain"], got["count_excl"], got["detail"]) == (7, 6, {"excluded": 1})
    assert got["count_other_board"] == 7 and got["count_other_gw"] == 7
    assert got["count_moved"] is None


@pytest.mark.parametrize("lane", LANES)
def test_cas_rechecks_the_echo_in_the_same_txn(rig, lane):
    """The echo bound before the gate is re-proven right before the CAS: a change to the row inside the txn (here
    by the caller's ``admission_check``) makes the claim refuse rather than adopt a row it no longer owns."""
    t = rig.card(lane)
    rig.echo_between_gate_and_txn()

    def steal():
        rig.conn.execute("UPDATE tasks SET lease_holder='worker-2' WHERE id=?", (t,))
        return False
    fn = kb.claim_review_task if lane == "review" else kb.claim_task
    assert fn(rig.conn, t, admission_check=steal) is None
    assert all(r["claim_lock"] is None for r in task_runs(rig.conn, t))


def test_cas_predicate_itself_names_the_echo_run(rig, monkeypatch):
    """Belt and braces: even if the re-proof were wrong, the CAS only adopts a running row whose current run is
    the echo's run id."""
    t = rig.card()
    rig.echo_between_gate_and_txn()
    real_bind = ka._bind_echo

    def bind_then_move(conn, task_id, gate):
        real_bind(conn, task_id, gate)
        if gate is not None and gate.echo is not None:
            conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id=?", (task_id,))
            monkeypatch.setattr(ge, "match_rows", lambda c, e: [e.run_id])
    monkeypatch.setattr(ka, "_bind_echo", bind_then_move)
    assert kb.claim_task(rig.conn, t) is None


@pytest.mark.parametrize("lane", LANES)
def test_unsupported_fence_platform_still_adopts_the_echo(rig, monkeypatch, lane):
    """Without admission.lock support the claim txn has no CPU/cap gate, but the CAS must still adopt the echo."""
    from hermes_cli import admission_fence as af
    monkeypatch.setattr(af, "SUPPORTED", False)
    t = rig.card(lane)
    rig.echo_between_gate_and_txn()
    claimed = claim(rig.conn, t, lane)
    assert claimed is not None and len(task_runs(rig.conn, t)) == 1


def test_duplicated_board_inode_is_counted_and_excluded_once(rig, monkeypatch):
    """A named-board entry that is the same file (symlink, same st_dev/st_ino) is skipped by the counter, so the own
    echo is excluded exactly once: 6 locals + own echo admits, the 8th claim is refused."""
    from hermes_cli import kanban_db_boards
    alias = rig.home / "alias-kanban.db"
    alias.symlink_to(rig.home / "kanban.db")
    monkeypatch.setattr(kanban_db_boards, "named_board_db_files", lambda: [("alias", alias)])
    rig.fill(6)
    t = rig.card()
    rig.echo_between_gate_and_txn()
    assert kb.claim_task(rig.conn, t) is not None
    assert mm.active_card_runs() == 7
    t8 = rig.card(title="eighth")
    assert kb.claim_task(rig.conn, t8) is None
    assert sync.pop_claim_deferral(t8) == "hub_capacity_full"
