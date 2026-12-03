"""Profile cleanup must inspect primary cron owners after SQLite quarantine."""
import sqlite3

import pytest

from hermes_cli.data_cleanup_holders import _refuse_cron_writers


def test_cleanup_primary_refuses_unavailable_owner_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "offline-token")
    with pytest.raises(RuntimeError, match="cannot inspect cron owners"):
        _refuse_cron_writers(tmp_path)
    assert not (tmp_path / "cron" / "executions.db").exists()


def test_cleanup_uses_target_home_not_launch_home(tmp_path, monkeypatch):
    from cron.storage.connection import Connection, Cursor
    from cron.storage.config import primary_config

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    target = tmp_path / "target"
    seen = []
    def execute(self, sql, parameters=()):
        seen.append(self.config.scope)
        return Cursor({"columns": [], "rows": [], "rowcount": 0})
    monkeypatch.setattr(Connection, "execute", execute)
    _refuse_cron_writers(target)
    assert seen == [primary_config(target).scope]


def test_cleanup_sqlite_without_file_does_not_create_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "0")
    _refuse_cron_writers(tmp_path)
    assert not (tmp_path / "cron").exists()


def test_cleanup_primary_still_refuses_live_execution(tmp_path, monkeypatch):
    from cron.storage.connection import Connection, Cursor
    from gateway import status

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
    monkeypatch.setattr(status, "get_process_start_time", lambda pid: 123)
    monkeypatch.setattr(Connection, "execute", lambda *a: Cursor({
        "columns": ["id", "pid", "process_started_at", "handoff_pending"],
        "rows": [["owned", 424242, 123, 0]], "rowcount": 1,
    }))
    with pytest.raises(RuntimeError, match="still owns"):
        _refuse_cron_writers(tmp_path)
