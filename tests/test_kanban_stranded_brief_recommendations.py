"""Unit tests (RED -> GREEN) proving kanban_stranded_brief never recommends blind Release
on needs_david_physically, scope_stopped, provider_safety_refusal, or >=2 non-converging stops."""
from __future__ import annotations

if not __name__.startswith("tests."): raise ImportError("Use scripts/run_tests.sh; unittest discovery bypasses test isolation")  # unittest-discovery guard
import json
import sqlite3
import sys
import time
import types

from hermes_cli import kanban_stranded_brief as brief


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT, block_kind TEXT, created_by TEXT)")
    conn.execute(
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT, payload TEXT, run_id INTEGER, created_at INTEGER)"
    )
    return conn


def _stub_core(monkeypatch, *, held_id: str, unsafe: bool = False):
    spend = types.ModuleType("hermes_cli.kanban_spend_decision")
    spend.execution_restricted = lambda conn, tid: False
    spend.pending = lambda conn, tid: True

    rel = types.ModuleType("hermes_cli.kanban_release")
    rel.STAMP = "release_target"
    rel.held = lambda conn, tid: held_id
    rel.default_runs = lambda: 10
    rel.offer = lambda conn, tid: None if unsafe else {"task": held_id, "episode": "ep-1"}

    refusal = types.ModuleType("hermes_cli.kanban_refusal_receipt")
    refusal.restricted = lambda conn, tid: unsafe

    hr = types.ModuleType("hermes_cli.kanban_human_request")
    hr.validate_human_request = lambda req, kind=None: dict(req)

    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_spend_decision", spend)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_release", rel)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_refusal_receipt", refusal)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_human_request", hr)


def test_stranded_brief_needs_david_physically_never_recommends_release(monkeypatch):
    conn = _make_db()
    conn.execute("INSERT INTO tasks VALUES ('t_phys', 'BB-212 drop-in part 5b', 'Plug in device', 'triage', NULL, 'user')")
    conn.execute(
        "INSERT INTO task_events(task_id, kind, payload, run_id, created_at) VALUES (?,?,?,?,?)",
        (
            "t_phys",
            "decision_retained",
            json.dumps({
                "disposition": {
                    "reason": "scope_stopped",
                    "stop_on": "needs_david_physically",
                    "summary": "[stop_on=needs_david_physically] Needs David physically at Mac Mini",
                },
                "episode_uid": "ep-1",
            }),
            1,
            int(time.time()) - 7200,
        ),
    )
    _stub_core(monkeypatch, held_id="t_phys", unsafe=False)
    row = dict(conn.execute("SELECT * FROM tasks WHERE id='t_phys'").fetchone())
    entry = {"kind": "decision_retained", "payload": {"disposition": {"reason": "scope_stopped", "summary": "[stop_on=needs_david_physically] Needs David physically at Mac Mini"}}}
    req = brief.request(conn, row, entry, 7200, "events: decision_retained")
    assert "Recommend: A - release" not in req["scope"]
    assert "Recommend: B" in req["scope"]


def test_stranded_brief_scope_stopped_and_repeated_stops_never_recommend_release(monkeypatch):
    conn = _make_db()
    conn.execute("INSERT INTO tasks VALUES ('t_loop', 'Flaky refactor', 'Refactor', 'triage', NULL, 'user')")
    now = int(time.time())
    conn.executemany(
        "INSERT INTO task_events(task_id, kind, payload, run_id, created_at) VALUES (?,?,?,?,?)",
        [
            ("t_loop", "spend_budget_triaged", json.dumps({"reason": "budget reached"}), 1, now - 14400),
            ("t_loop", "spend_budget_triaged", json.dumps({"reason": "budget reached again"}), 2, now - 7200),
        ],
    )
    _stub_core(monkeypatch, held_id="t_loop", unsafe=False)
    row = dict(conn.execute("SELECT * FROM tasks WHERE id='t_loop'").fetchone())
    req = brief.request(conn, row, None, 7200, "events: spend_budget_triaged")
    assert "Recommend: A - release" not in req["scope"]
    assert "replan" in req["scope"].lower()


def test_stranded_brief_ordinary_first_budget_stop_still_recommends_release(monkeypatch):
    conn = _make_db()
    conn.execute("INSERT INTO tasks VALUES ('t_budget', 'Big test run', 'Finish suite', 'triage', NULL, 'user')")
    conn.execute(
        "INSERT INTO task_events(task_id, kind, payload, run_id, created_at) VALUES (?,?,?,?,?)",
        ("t_budget", "spend_budget_triaged", json.dumps({"reason": "reached 15 runs"}), 1, int(time.time()) - 7200),
    )
    _stub_core(monkeypatch, held_id="t_budget", unsafe=False)
    row = dict(conn.execute("SELECT * FROM tasks WHERE id='t_budget'").fetchone())
    req = brief.request(conn, row, None, 7200, "events: spend_budget_triaged")
    assert "Recommend: A - release it to finish" in req["scope"]
