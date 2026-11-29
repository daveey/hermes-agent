"""F5: the Board echo of THIS claim's own lease grant must not count against, or lose, the claim it belongs to.

The Board's ``grantLease`` writes the card ``running`` with the new run and ``lease_holder`` = the claimer
(hermes-hub worker/src/transitions.ts; ``FakeService(lease_runs=True)`` mirrors it). ``claim_gate`` acquires that
grant over the network BEFORE ``claim_transaction`` takes the write txn and admission.lock, so the sync pull can
apply the echo in between: the row is then ``running``, ``claim_lock IS NULL``, own holder. Before the fix:

* ``active_card_runs()`` counted that row (own holder), so six real local runs + this claim's own unused grant read
  7/7 and the final gate refused ``hub_capacity_full`` (a foreign worker's lockless echo read 6/7);
* even with room under the cap, the CAS ``WHERE status = <lane> AND claim_lock IS NULL`` lost to the echoed
  ``running`` status, so the claim silently returned None and released its grant.

Every case runs real ``claim_task`` / ``claim_review_task`` with the real lease client (``HubLeaseClient`` over
``FakeService``) and a real sync round (``sync_board``) interleaved at the named point. Only the ~1 s CPU sample is
substituted. Nothing reads or writes live state: the installation root is under ``tmp_path``.
"""


from __future__ import annotations


import sqlite3


import threading


import time


import pytest


from hermes_cli import kanban_admission as ka


from hermes_cli import kanban_db as kb


from hermes_cli import kanban_db_connect as kbc


from hermes_cli import kanban_db_sync as sync


from hermes_cli import kanban_grant_echo as ge


from hermes_cli import kanban_sync_client as ksc


from hermes_cli import machine_cpu_metrics as cm


from hermes_cli import machine_metrics as mm


from tests.hermes_cli import kanban_sync_support as support


from tests.hermes_cli.kanban_sync_fake_board import FakeService


from tests.hermes_cli.hub_admission_support import locked


pytestmark = pytest.mark.platforms("posix")


ME, BOARD = "hub", "default"


LANES = ["ready", "review"]


def _config(home, cap):
    (home / "config.yaml").write_text(
        f"kanban:\n  max_in_progress: {cap}\n  admission:\n    cpu_busy_below_pct: 50\n"
        "  sync:\n    enabled: true\n")


class Rig:
    def __init__(self, tmp_path, monkeypatch, cap=7):
        self.home = support.kanban_home(tmp_path, monkeypatch)
        _config(self.home, cap)
        self.svc = FakeService(lease_runs=True)
        self.conn = kbc.connect(self.home / "kanban.db")
        ksc.ensure_identity(self.conn, BOARD, ME)
        sync.set_mode(self.conn, "primary")
        self._previous = sync.set_lease_client(ksc.HubLeaseClient(self.svc.hub(ME)))
        self.samples = []
        mm.record_hub_cpu_sample({"cpu_busy_pct": 10.0, "cpu_busy_window_ms": 1000,
                                  "cpu_busy_sample_end_ms": int(time.time() * 1000)}, root=self.home)
        self.mp = monkeypatch
        locked(monkeypatch, self._sample)

    def _sample(self, *a, **k):
        self.samples.append(time.monotonic())
        return {"cpu_busy_pct": 10.0, "cpu_busy_window_ms": 1000, "cpu_busy_sample_end_ms": int(time.time() * 1000)}

    def close(self):
        sync.set_lease_client(self._previous)
        self.conn.close()

    def round(self):
        res = ksc.sync_board(BOARD, self.home / "kanban.db", self.svc.hub(ME), ME)
        assert res.error is None and (res.push is None or res.push.rejected == 0), res
        # The real sampler runs every 5 s; these multi-round echo scenarios can
        # outlive prelease freshness. Refresh its file, not production limits.
        mm.record_hub_cpu_sample({"cpu_busy_pct": 10.0, "cpu_busy_window_ms": 1000,
                                  "cpu_busy_sample_end_ms": int(time.time() * 1000)}, root=self.home)
        return res

    def card(self, lane="ready", title="echo"):
        t = kb.create_task(self.conn, title=title, assignee="worker")
        if lane == "review":
            with kb.write_txn(self.conn):
                self.conn.execute("UPDATE tasks SET status='review' WHERE id=?", (t,))
        self.round()
        return t

    def fill(self, n):
        started = []
        for i in range(n):
            t = self.card(title=f"local{i}")
            got = kb.claim_task(self.conn, t, claimer=f"{kb._host_prefix()}:{i}")
            assert got is not None, sync.pop_claim_deferral(t)
            started.append(t)
        self.round()
        assert mm.active_card_runs() == n
        return started

    def echo_between_gate_and_txn(self, before_txn=None):
        """Wrap the real ``claim_gate``: after the Board grants, run a real sync round (the grant's echo is applied)
        before the claim transaction starts, as the gateway's sync loop can."""
        real = sync.claim_gate
        seen = {}

        def gate_then_pull(conn, task_id, expires, lane="ready"):
            gate = real(conn, task_id, expires, lane)
            if gate.lease is not None:
                seen["gate"] = gate
                self.round()
                if before_txn:
                    before_txn(conn, task_id, gate)
            return gate

        self.mp.setattr(sync, "claim_gate", gate_then_pull)
        return seen

    def row(self, t):
        return self.conn.execute("SELECT status, claim_lock, lease_holder, current_run_id FROM tasks WHERE id=?",
                                 (t,)).fetchone()


def claim(conn, t, lane):
    return (kb.claim_review_task if lane == "review" else kb.claim_task)(conn, t)


def task_runs(conn, t):
    return [dict(r) for r in conn.execute("SELECT id, uid, status, claim_lock FROM task_runs WHERE task_id=?",
                                          (t,))]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        yield r
    finally:
        r.close()


def _mutate(conn, sql, args=()):
    with kb.write_txn(conn):
        conn.execute("UPDATE kanban_sync_state SET applying = 1")
        conn.execute(sql, args)
        conn.execute("UPDATE kanban_sync_state SET applying = 0")


MISMATCHES = {
    # The echo's holder is not this gateway (a foreign worker's grant is not ours to exclude; it isn't counted).
    "foreign_holder": ("UPDATE tasks SET lease_holder='worker-2' WHERE id=?", "foreign"),
    "null_holder": ("UPDATE tasks SET lease_holder=NULL WHERE id=?", "counted"),
    "expired_lease": ("UPDATE tasks SET lease_expires=1000 WHERE id=?", "counted"),
    "missing_lease_expiry": ("UPDATE tasks SET lease_expires=NULL WHERE id=?", "counted"),
    "run_uid_mismatch": ("UPDATE task_runs SET uid='other-run' WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                         "counted"),
    "no_current_run": ("UPDATE tasks SET current_run_id=NULL WHERE id=?", "counted"),
    "locked_row": ("UPDATE tasks SET claim_lock='someone:1' WHERE id=?", "counted"),
    "locked_run": ("UPDATE task_runs SET claim_lock='someone:1' WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                   "counted"),
    "ended_run": ("UPDATE task_runs SET ended_at=5 WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)", "counted"),
    "terminal_run": ("UPDATE task_runs SET status='released' WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                     "counted"),
    "run_of_other_task": ("UPDATE task_runs SET task_id='t_other' WHERE id=(SELECT current_run_id FROM tasks WHERE id=?)",
                          "counted"),
    "not_running": ("UPDATE tasks SET status='blocked' WHERE id=?", "not_counted"),
}


class _Gate:
    """A copy of a real gate's identity with one field changed (for the predicate-by-predicate proofs below)."""

    def __init__(self, real, **over):
        self.lease = over.get("lease", real.lease)
        self._ids = over.get("ids", real._ids)
        self.consumed = over.get("consumed", False)
