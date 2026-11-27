"""Real snapshot CLI import budget, with a real dispatcher-produced snapshot."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_governors as governors
from tests.hermes_cli import test_kanban_governors as helpers

board = helpers.board
clean = helpers.clean


@pytest.mark.parametrize("flags", [[], ["--json"], ["--board", "default"],
                                  ["--board", "default", "--json"], ["--json", "--board", "default"]])
def test_snapshot_cli_does_not_import_dispatch(board, monkeypatch, flags):
    helpers._usage(monkeypatch, [helpers.RESERVE + 7])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="snapshot import guard", assignee="default")
        helpers._tick(conn)
        recorded = governors.card(conn, tid)
        assert recorded and recorded["governor"] == "llm_pool"
        from hermes_cli.kanban_why_fast import read_answer
        path = governors._db_path(conn)
        assert read_answer(path, tid), recorded
    env = dict(os.environ)
    env["HERMES_KANBAN_HOME"] = str(board)
    for key in list(env):
        if key.startswith("HERMES_KANBAN_") and key != "HERMES_KANBAN_HOME":
            env.pop(key)
    code = """import runpy, sys
try:
    runpy.run_module('hermes_cli.main', run_name='__main__')
except SystemExit as exc:
    assert exc.code in (None, 0), exc.code
for name in ('hermes_cli.kanban', 'hermes_cli.kanban_db', 'hermes_cli.kanban_db_dispatch',
             'hermes_cli.kanban_governors_explain', 'hermes_cli.kanban_governors_cli',
             'hermes_cli.kanban_sync_cpu', 'hermes_cli.loop_accounting',
             'hermes_cli.http_body_accounting', 'hermes_cli.loop_callback_latency'):
    assert name not in sys.modules, name
if '--json' in sys.argv:
    assert 'hermes_cli.kanban_governors' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code, "kanban", "why", tid, *flags],
                            cwd=Path(__file__).resolve().parents[2], env=env, text=True, capture_output=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    if "--json" in flags:
        answer = json.loads(result.stdout)
        assert answer["source"] == "snapshot"
        assert answer["first_stop"]["governor"] == "llm_pool"
        assert answer["first_stop"]["label"]
        assert answer["first_stop"]["source"]
    else:
        assert f"{tid} (ready, board default): stopped by" in result.stdout
        assert "(snapshot," in result.stdout
        assert recorded["label"] in result.stdout


def test_snapshot_reader_fallbacks_and_parity(board, monkeypatch):
    from hermes_cli import kanban_why_fast as fast
    from hermes_cli import kanban_governors_cli as cli

    helpers._usage(monkeypatch, [helpers.RESERVE + 7])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="reader parity", assignee="default")
        helpers._tick(conn)
        path = governors._db_path(conn)
        snap_path = governors.snapshot_path(conn)
        original = json.loads(snap_path.read_text())
        # Both readers must observe the same source age; real I/O can cross a
        # rounding boundary between them. Keep age parity in the assertion.
        monkeypatch.setattr(fast.time, "time", lambda: original["tick_at"] + 1)
        expected = cli.why(conn, tid)
        actual = fast.read_answer(path, tid)
        assert actual is not None
        for result in (expected, actual):
            result.pop("elapsed_s")
            assert result["age_s"] == result["first_stop"]["age_s"] == result["recorded"]["age_s"] == 1.0
        assert actual == expected
        for update in ({"version": 999}, {"tick_at": 0}, {"tick_at": 1e20},
                       {"cards": {}}, {"cards": []}, {"tick_at": "invalid"}):
            snap_path.write_text(json.dumps({**original, **update}))
            assert fast.read_answer(path, tid) is None, update
        old = json.loads(json.dumps(original))
        old["cards"][tid].pop("source")
        snap_path.write_text(json.dumps(old))
        assert fast.read_answer(path, tid) is None
        snap_path.write_text("not json")
        assert fast.read_answer(path, tid) is None
        snap_path.unlink()
        assert fast.read_answer(path, tid) is None
        snap_path.write_text(json.dumps(original))
        assert fast.read_answer(path, "missing") is None
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        conn.commit()
        assert fast.read_answer(path, tid) is None


@pytest.mark.parametrize("current_status", ["running", "done", "scheduled", "archived", None])
def test_canonical_reader_rejects_changed_status_like_fast_reader(board, monkeypatch, current_status):
    """A worker can claim after the hub tick; the saved ready stop is no longer current."""
    from hermes_cli import kanban_why_fast as fast
    from hermes_cli import kanban_governors_cli as cli

    helpers._usage(monkeypatch, [helpers.RESERVE + 7])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="claimed after recorded stop", assignee="default")
        helpers._tick(conn)
        path = governors._db_path(conn)
        original = governors.snapshot_path(conn).read_bytes()
        first = fast.read_answer(path, tid)
        assert first is not None and first["status"] == "ready"
        assert cli.why(conn, tid)["source"] == "snapshot"
        if current_status is None:
            conn.execute("DELETE FROM tasks WHERE id=?", (tid,))
        else:
            conn.execute("UPDATE tasks SET status=? WHERE id=?", (current_status, tid))
        conn.commit()
        assert fast.read_answer(path, tid) is None
        assert governors.card(conn, tid) is None
        answer = cli.why(conn, tid)
        if current_status is None:
            assert answer.get("error")
        else:
            assert answer["source"] == "dry_run"
            assert answer["status"] == current_status
        assert governors.snapshot_path(conn).read_bytes() == original


@pytest.mark.parametrize("json_flags", [[], ["--json"]])
def test_fast_cli_defers_fences_and_unsupported_flags(monkeypatch, tmp_path, json_flags):
    from hermes_cli import kanban_why_fast as fast

    def unexpected(*args, **kwargs):
        raise AssertionError("must defer before reading")

    monkeypatch.setattr(fast, "read_answer", unexpected)
    for key in ("HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT",
                "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        with monkeypatch.context() as m:
            m.setenv(key, "fenced")
            assert fast.try_cli(["kanban", "why", "task", *json_flags]) is False
    for args in (["kanban", "why"], ["kanban", "why", "task", "--live"],
                 ["kanban", "why", "task", "--json", "--live"],
                 ["kanban", "why", "task", "--json", "--unknown"],
                 ["kanban", "why", "task", "--board", "../escape", "--json"]):
        assert fast.try_cli(args) is False
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    (tmp_path / "kanban").mkdir()
    (tmp_path / "kanban" / "current").write_text("other")
    assert fast.try_cli(["kanban", "why", "task", *json_flags]) is False


def test_fast_entry_preserves_container_routing(monkeypatch):
    from hermes_cli import _startup_fast as startup
    from hermes_cli import kanban_why_fast as fast

    calls = []
    monkeypatch.setattr(fast, "try_cli", lambda args: calls.append(args) or True)
    monkeypatch.setattr(startup, "container_mode_may_be_active", lambda: True)
    args = ["kanban", "why", "task", "--json"]
    assert startup.try_fast_readonly(args) is False
    assert calls == []
    monkeypatch.setattr(startup, "container_mode_may_be_active", lambda: False)
    assert startup.try_fast_readonly(args) is True
    assert calls == [args]
