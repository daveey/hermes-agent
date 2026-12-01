"""Aurora-primary handoffs are host-durable coordination state, not per-instance memory.

Regression for the #4944 review blocker: ``_aurora_handoffs`` was a per-``SessionDB`` dict, so a
handoff requested by the CLI/TUI never reached the gateway watcher in another instance or process.
Handoffs now live in the shared ``aurora-coordination.db`` map; the control plane is only asked
for the session row, and never while that coordination transaction is held.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from hermes_state import SessionDB
from tests.hermes_cli.test_aurora_sessions import fake_cp
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

primary = fidelity_tests._primary_fixture
_ = fake_cp  # fixture re-export; ``primary`` requests it by name

_CHILD = (
    "import sys; from hermes_state import SessionDB; "
    "db = SessionDB(sys.argv[1]); op, sid = sys.argv[2], sys.argv[3]; "
    "r = {'request': lambda: db.request_handoff(sid, 'discord'), 'claim': lambda: db.claim_handoff(sid),"
    " 'complete': lambda: db.complete_handoff(sid), 'has': db.has_pending_handoffs,"
    " 'state': lambda: db.get_handoff_state(sid)}[op](); print(repr(r)); db.close()"
)


def _child(tmp_path, op, sid="fidelity"):
    env = {**os.environ, "HERMES_AURORA_PRIMARY": "1", "HERMES_AURORA_SESSIONS": "1",
           "HERMES_HOME": str(tmp_path)}
    done = subprocess.run([sys.executable, "-c", _CHILD, str(tmp_path / "state.db"), op, sid],
                          env=env, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1]


def test_single_instance_lifecycle_semantics(primary):
    db, _cp = primary
    assert db.get_handoff_state("fidelity") == {"state": None, "platform": None, "error": None}
    assert not db.has_pending_handoffs() and db.list_pending_handoffs() == []
    assert not db.claim_handoff("fidelity")  # nothing to claim
    db.complete_handoff("unknown")  # no record: no-op, never invents one
    assert db.get_handoff_state("unknown") == {"state": None, "platform": None, "error": None}

    assert db.request_handoff("fidelity", "telegram")
    assert not db.request_handoff("fidelity", "discord")  # in flight
    assert db.get_handoff_state("fidelity") == {"state": "pending", "platform": "telegram", "error": None}
    [row] = db.list_pending_handoffs()
    assert row["id"] == "fidelity" and row["handoff_state"] == "pending" and row["handoff_platform"] == "telegram"

    assert db.claim_handoff("fidelity") and not db.claim_handoff("fidelity")
    assert db.get_handoff_state("fidelity")["state"] == "running"
    assert not db.has_pending_handoffs() and db.list_pending_handoffs() == []
    assert not db.request_handoff("fidelity", "discord")  # running blocks re-request
    assert not db.fail_handoff("fidelity", "gave up", only_states=("pending",))  # waiter CAS loses to the claim
    assert db.get_handoff_state("fidelity")["state"] == "running"

    db.complete_handoff("fidelity")
    assert db.get_handoff_state("fidelity") == {"state": "completed", "platform": "telegram", "error": None}
    assert db.request_handoff("fidelity", "discord")  # completed may hand off again
    assert db.get_handoff_state("fidelity")["platform"] == "discord"


def test_fail_handoff_records_truncated_error_and_allows_retry(primary):
    db, _cp = primary
    assert not db.fail_handoff("fidelity", "no record")
    assert db.request_handoff("fidelity", "telegram")
    assert db.fail_handoff("fidelity", "x" * 900, only_states=("pending",))
    rec = db.get_handoff_state("fidelity")
    assert rec["state"] == "failed" and rec["error"] == "x" * 500
    assert not db.has_pending_handoffs()
    assert db.request_handoff("fidelity", "telegram")  # failed may be re-requested
    assert db.get_handoff_state("fidelity")["error"] is None
    assert db.claim_handoff("fidelity")
    assert db.fail_handoff("fidelity", "watcher failed its own claim")  # unconditional
    assert db.get_handoff_state("fidelity")["state"] == "failed"


def test_two_instances_share_one_handoff_queue(primary):
    cli, _cp = primary
    gateway = SessionDB(cli.db_path)
    try:
        assert not gateway.has_pending_handoffs()
        assert cli.request_handoff("fidelity", "telegram")
        # The gateway watcher (another instance) must see the CLI's request.
        assert gateway.has_pending_handoffs()
        assert [r["id"] for r in gateway.list_pending_handoffs()] == ["fidelity"]
        assert gateway.get_handoff_state("fidelity")["platform"] == "telegram"
        assert not gateway.request_handoff("fidelity", "discord")
        assert gateway.claim_handoff("fidelity")
        assert not cli.claim_handoff("fidelity")  # exactly one claimant
        assert not cli.has_pending_handoffs()
        assert cli.get_handoff_state("fidelity")["state"] == "running"
        gateway.complete_handoff("fidelity")
        assert cli.get_handoff_state("fidelity")["state"] == "completed"
    finally:
        gateway.close()


def test_queue_survives_reopen_and_lists_oldest_first(primary):
    db, cp = primary
    db.create_session("older", "telegram", session_key="chat:older", chat_id="1", user_id="u")
    db.create_session("newer", "telegram", session_key="chat:newer", chat_id="2", user_id="u")
    for hour, sid in enumerate(("older", "fidelity", "newer")):  # fidelity sorts first by key, not by age
        cp.sessions[sid]["started_at"] = f"2026-11-30T0{hour + 1}:00:00+00:00"
    for sid in ("newer", "fidelity", "older"):
        assert db.request_handoff(sid, "discord")
    db.close()
    reopened = SessionDB(db.db_path)
    try:
        assert reopened.has_pending_handoffs()
        assert [r["id"] for r in reopened.list_pending_handoffs()] == ["older", "fidelity", "newer"]
    finally:
        reopened.close()


def test_pending_handoff_without_control_plane_session_is_not_listed(primary):
    db, _cp = primary
    assert db.request_handoff("never-created", "telegram")
    assert db.has_pending_handoffs()
    assert db.list_pending_handoffs() == []


def test_concurrent_instances_yield_a_single_claimant(primary):
    db, _cp = primary
    assert db.request_handoff("fidelity", "telegram")
    others = [SessionDB(db.db_path) for _ in range(3)]
    barrier = threading.Barrier(len(others) + 1)
    wins: list[bool] = []

    def claim(inst):
        barrier.wait(10)
        wins.append(inst.claim_handoff("fidelity"))

    try:
        threads = [threading.Thread(target=claim, args=(inst,)) for inst in [db, *others]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert all(not t.is_alive() for t in threads)
        assert sorted(wins) == [False, False, False, True]
    finally:
        for inst in others:
            inst.close()


def test_handoff_crosses_process_boundary_both_ways(primary, tmp_path):
    db, _cp = primary
    assert _child(tmp_path, "request") == "True"  # CLI process requests
    assert db.get_handoff_state("fidelity") == {"state": "pending", "platform": "discord", "error": None}
    assert [r["id"] for r in db.list_pending_handoffs()] == ["fidelity"]
    assert db.claim_handoff("fidelity")  # gateway process claims
    assert _child(tmp_path, "claim") == "False"
    assert _child(tmp_path, "has") == "False"
    assert "'running'" in _child(tmp_path, "state")
    assert _child(tmp_path, "complete") == "None"
    assert db.get_handoff_state("fidelity")["state"] == "completed"
    assert _child(tmp_path, "request") == "True"  # completed handoff can be requested again


def test_reclaim_fails_running_rows_left_by_a_dead_process(primary, tmp_path):
    db, _cp = primary
    assert db.reclaim_stale_running_handoffs("gateway restarted") == []
    assert _child(tmp_path, "request") == "True"
    assert _child(tmp_path, "claim") == "True"  # claimant process exits without completing
    assert db.request_handoff("fidelity", "telegram") is False  # poisoned until reclaimed
    assert db.reclaim_stale_running_handoffs("gateway restarted") == ["fidelity"]
    assert db.get_handoff_state("fidelity") == {"state": "failed", "platform": "discord", "error": "gateway restarted"}
    assert db.reclaim_stale_running_handoffs("gateway restarted") == []
    assert db.request_handoff("fidelity", "telegram")


def test_pending_list_releases_coordination_transaction_before_control_plane_http(primary, monkeypatch):
    """Another instance/process must be able to write handoffs while list_pending awaits the CP."""
    from hermes_cli import aurora_sessions

    db, cp = primary
    assert db.request_handoff("fidelity", "telegram")
    client = aurora_sessions._get_client()
    original = client.send
    probed: list[str] = []

    def send(request, **kwargs):
        if request.url.path.startswith("/v1/sessions/fidelity"):
            conn = sqlite3.connect(db._aurora_coord.path, timeout=0.2)
            try:
                conn.execute("BEGIN IMMEDIATE")  # raises "database is locked" while a transaction is held
                conn.rollback()
                probed.append("free")
            finally:
                conn.close()
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    cp.requests.clear()
    assert [r["id"] for r in db.list_pending_handoffs()] == ["fidelity"]
    assert probed == ["free"]
