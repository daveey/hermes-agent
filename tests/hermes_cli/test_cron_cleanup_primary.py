"""Profile cleanup must inspect primary cron owners after SQLite quarantine."""
import sqlite3

import pytest

from hermes_cli.data_cleanup_holders import _refuse_cron_writers


def _activate(home):
    import json
    from cron.storage.config import primary_config
    home.mkdir(parents=True, exist_ok=True)
    config = primary_config(home)
    assert config is not None
    (home / "cron-aurora-primary.json").write_text(json.dumps({"version": 1, "scope": config.scope}))


def test_cleanup_primary_refuses_unavailable_owner_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "offline-token")
    _activate(tmp_path)
    with pytest.raises(RuntimeError, match="cannot inspect cron owners"):
        _refuse_cron_writers(tmp_path)
    assert not (tmp_path / "cron" / "executions.db").exists()


def test_cleanup_uses_target_home_not_launch_home(tmp_path, monkeypatch):
    from cron.storage.connection import Connection, Cursor
    from cron.storage.config import primary_config

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    target = tmp_path / "target"
    _activate(target)
    seen = []
    def exec_batch(self, statements, *, read_only=False, timeout=30):
        seen.append(self.config.scope)
        assert read_only is True and self._tx_id is None
        return [Cursor({"columns": [], "rows": [], "rowcount": 0})]
    monkeypatch.setattr(Connection, "exec_batch", exec_batch)
    _refuse_cron_writers(target)
    assert seen == [primary_config(target).scope]


def test_cleanup_unselected_store_fails_closed_without_creating_local_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    with pytest.raises(RuntimeError, match="cannot inspect cron owners"):
        _refuse_cron_writers(tmp_path)
    assert not (tmp_path / "cron").exists()


def test_cleanup_primary_still_refuses_live_execution(tmp_path, monkeypatch):
    from cron.storage.connection import Connection, Cursor
    from gateway import status

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
    monkeypatch.setattr(status, "get_process_start_time", lambda pid: 123)
    monkeypatch.setattr(Connection, "exec_batch", lambda *a, **k: [Cursor({
        "columns": ["id", "pid", "process_started_at", "handoff_pending"],
        "rows": [["owned", 424242, 123, 0]], "rowcount": 1,
    })])
    _activate(tmp_path)
    with pytest.raises(RuntimeError, match="still owns"):
        _refuse_cron_writers(tmp_path)


def test_unmigrated_primary_home_cleanup_refuses_without_receipt(tmp_path, monkeypatch):
    from gateway import status
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
    monkeypatch.setattr(status, "get_process_start_time", lambda pid: 123)
    path = tmp_path / "cron" / "executions.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE executions (id, pid, process_started_at, handoff_pending, status)")
        conn.execute("INSERT INTO executions VALUES ('owned',424242,123,0,'running')")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(RuntimeError, match="missing cron activation receipt"):
        _refuse_cron_writers(tmp_path)


def test_invalid_activation_prevents_owner_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    (tmp_path / "cron-aurora-primary.json").write_text("not-json")
    with pytest.raises(RuntimeError, match="cannot inspect cron owners"):
        _refuse_cron_writers(tmp_path)
