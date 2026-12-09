"""Evidence cache operations never acquire SQLite and release their file lock on failure."""
import json
import sqlite3

import pytest

from agent import verification_evidence as ve


@pytest.fixture(autouse=True)
def ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    def veto(*args, **kwargs):
        pytest.fail("the evidence cache acquired SQLite")
    monkeypatch.setattr(sqlite3, "connect", veto)


def test_ledger_operations_do_not_acquire_an_engine(tmp_path):
    event = ve.record_terminal_result(command="python -m pytest", cwd=tmp_path,
                                      session_id="s1", exit_code=0, output="1 passed")
    assert event is not None
    assert ve.verification_status(session_id="s1", cwd=tmp_path)["status"] == "passed"
    ve.mark_workspace_edited(session_id="s1", cwd=tmp_path, paths=["mod.py"])
    assert ve.verification_status(session_id="s1", cwd=tmp_path)["status"] == "stale"
    assert not (ve.get_hermes_home() / "verification_evidence.db").exists()


def test_exception_rolls_back_and_releases_lock(tmp_path):
    ve.record_verify_run(root=tmp_path, ok=True)
    before = ve._db_path().read_bytes()
    with pytest.raises(RuntimeError, match="injected"):
        with ve._transaction() as data:
            data["events"].clear()
            raise RuntimeError("injected")
    assert ve._db_path().read_bytes() == before
    assert ve.verification_status(session_id=None, cwd=tmp_path)["status"] == "passed"


def test_bad_json_is_preserved_and_lock_released(tmp_path):
    path = ve._db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    with pytest.raises(json.JSONDecodeError):
        with ve._transaction():
            pass
    assert path.read_text() == "{"
    path.unlink()
    assert ve.record_verify_run(root=tmp_path, ok=True) is not None


def test_cross_process_writers_keep_every_event_and_legacy_bytes(tmp_path):
    import os
    import subprocess
    import sys
    legacy = ve.get_hermes_home() / "verification_evidence.db"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"retained historical database bytes")
    code = ("from agent.verification_evidence import record_verify_run; "
            "import sys; assert record_verify_run(root=sys.argv[1], ok=True) is not None")
    children = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
                                env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for _ in range(4)]
    try:
        for child in children:
            stdout, stderr = child.communicate(timeout=30)
            assert child.returncode == 0, (stdout, stderr)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
    data = json.loads(ve._db_path().read_text())
    assert len(data["events"]) == 4
    assert len({event["id"] for event in data["events"]}) == 4
    assert legacy.read_bytes() == b"retained historical database bytes"


def test_status_read_does_not_republish_cache(tmp_path):
    ve.record_verify_run(root=tmp_path, ok=True)
    before = ve._db_path().stat().st_mtime_ns
    assert ve.verification_status(session_id=None, cwd=tmp_path)["status"] == "passed"
    assert ve._db_path().stat().st_mtime_ns == before
