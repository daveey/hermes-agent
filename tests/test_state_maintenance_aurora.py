"""Unit tests for SessionDB maintenance and `hermes sessions prune` under HERMES_AURORA_PRIMARY=1."""

from __future__ import annotations
if not __name__.startswith("tests."): raise ImportError("Use scripts/run_tests.sh; unittest discovery bypasses test isolation")  # unittest-discovery guard

import argparse
import time
from argparse import Namespace

import httpx
import pytest

import hermes_cli.main  # import before the home-I/O guard: its startup realpaths sys.path entries, which sit under the real Hermes home on installed hosts
from hermes_cli import aurora_sessions, sessions_cmd
from hermes_cli.cli_auto_maintenance import run_sessions_retention
from hermes_cli.subcommands.sessions import build_sessions_parser
from hermes_state import SessionDB


def _prune_args(**overrides) -> Namespace:
    base = {
        "sessions_action": "prune",
        "dry_run": False,
        "yes": False,
        "force": False,
        "never_active": False,
        "include_archived": False,
        "include_pinned": False,
        "local_sqlite": False,
        **{name: None for name in sessions_cmd._FILTER_ARGS},
    }
    base.update(overrides)
    return Namespace(**base)


def _seed_sqlite_fixture(db_path) -> None:
    """Create a real local SQLite state.db with old/new/pinned/open sessions."""
    with aurora_sessions.local_sqlite_override():
        db = SessionDB(db_path=db_path)
        try:
            now = time.time()
            old_ts = now - 60 * 86400
            fresh_ts = now - 2 * 86400

            for sid, title, ts, ended, pinned in (
                ("old-ended-1", "Old ended session 1", old_ts, old_ts, False),
                ("old-ended-2", "Old ended session 2", old_ts - 86400, old_ts - 86400, False),
                ("old-pinned", "Old pinned session", old_ts, old_ts, True),
                ("old-open", "Old still open session", old_ts, None, False),
                ("fresh-ended", "Fresh ended session", fresh_ts, fresh_ts, False),
            ):
                db.create_session(sid, source="cli")
                db.set_session_title(sid, title)
                db.append_message(sid, "user", f"hello from {sid}")
                with db._lock:
                    db._conn.execute(
                        "UPDATE sessions SET started_at=?, last_activity_at=?, ended_at=? WHERE id=?",
                        (ts, ts, ended, sid),
                    )
                    db._conn.execute(
                        "UPDATE messages SET timestamp=? WHERE session_id=?",
                        (ts, sid),
                    )
                    db._conn.commit()
                if pinned:
                    db.set_session_pinned(sid, True)
        finally:
            db.close()


def test_maintenance_methods_safe_under_aurora_primary(monkeypatch, tmp_path):
    """Every SessionMaintenanceMixin method returns cleanly and touches zero SQLite under _aurora_primary=True."""
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    store_dir = tmp_path / "store"
    db_path = store_dir / "state.db"
    db = SessionDB(db_path=db_path)
    try:
        assert db._aurora_primary is True
        assert db._conn is None

        assert db.count_prune_matches(older_than_days=30) == 0
        assert db.count_prune_matches(older_than_days=30, pinned_only=True) == 0
        assert db.count_open_prune_matches(older_than_days=30) == 0
        assert db.list_prune_candidates(older_than_days=30) == []
        assert db.list_prune_candidates(older_than_days=30, whole_lineages=True) == []
        assert db.prune_sessions(older_than_days=30) == 0
        assert db.archive_stale_sessions(idle_days=3) == 0
        assert db.maybe_auto_archive(idle_days=3) == {"skipped": True, "archived": 0}
        assert db.empty_draft_ids() == []
        assert db.archive_empty_drafts() == 0
        assert db.maybe_archive_empty_drafts() == 0
        assert db.prune_empty_ghost_sessions(sessions_dir=store_dir / "sessions") == 0
        assert db.sweep_orphaned_sessions(max_idle_seconds=3600) == []
        assert db.end_subagents_of_ended_parents(max_idle_seconds=3600) == []
        assert db.logical_size_bytes() is None
        assert db._freelist_ratio() is None
        assert db.vacuum() == 0
        assert db.maybe_prune_source_retention({"cron": 7}) == {
            "skipped": True,
            "pruned": {},
            "closed": {},
        }
        assert db.maybe_auto_prune_and_vacuum(retention_days=30, vacuum=True) == {
            "skipped": True,
            "pruned": 0,
            "closed": 0,
            "vacuumed": False,
        }

        # Validation still fires before the Aurora early return.
        with pytest.raises(ValueError, match="include_open is archive-only"):
            db.prune_sessions(older_than_days=30, include_open=True)
        with pytest.raises(ValueError, match="older_than_days must be >= 0"):
            db.count_prune_matches(older_than_days=-1)

        # Zero SQLite files or maintenance lock files created on disk.
        assert not store_dir.exists()
    finally:
        db.close()


def test_auto_prune_background_retention_never_crashes_under_aurora_primary(monkeypatch, tmp_path, caplog):
    """Startup/background retention (`sessions.auto_prune: true`) is a clean no-op under HERMES_AURORA_PRIMARY=1."""
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    store_dir = tmp_path / "store"
    db = SessionDB(db_path=store_dir / "state.db")
    try:
        cfg = {
            "auto_archive": True,
            "auto_archive_days": 3,
            "source_retention_days": {"cron": 7, "subagent": 7},
            "auto_prune": True,
            "retention_days": 30,
            "vacuum_after_prune": True,
            "min_interval_hours": 0,
        }
        with caplog.at_level("WARNING"):
            run_sessions_retention(db, cfg, store_dir / "sessions")
        assert not [rec for rec in caplog.records if "failed" in rec.getMessage().lower()]
        assert not store_dir.exists()
    finally:
        db.close()


def test_count_prune_matches_guards_none_from_read_one(monkeypatch, tmp_path):
    """Direct _read_one() returning None never triggers TypeError in count_*_prune_matches."""
    monkeypatch.delenv("HERMES_AURORA_PRIMARY", raising=False)
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        monkeypatch.setattr(db, "_read_one", lambda _sql, _params=(): None)
        assert db.count_prune_matches(older_than_days=30) == 0
        assert db.count_prune_matches(older_than_days=30, pinned_only=True) == 0
        assert db.count_open_prune_matches(older_than_days=30) == 0
    finally:
        db.close()


def test_cli_sessions_prune_dry_run_under_aurora_primary(monkeypatch, tmp_path, capsys):
    """`hermes sessions prune --older-than 30 --dry-run` reports Aurora-primary cleanly without crashing."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setattr("hermes_cli.sessions_owner.live_owner", lambda: None)

    args = _prune_args(older_than="30", dry_run=True)
    rc = sessions_cmd.cmd_sessions(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert "HERMES_AURORA_PRIMARY=1" in out
    assert "--local-sqlite" in out
    assert not (tmp_path / "state.db").exists()


def test_cli_sessions_prune_reports_legacy_sqlite_size_under_aurora_primary(monkeypatch, tmp_path, capsys):
    """When a legacy state.db exists on disk, Aurora-primary prune reports its path and --local-sqlite hint."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setattr("hermes_cli.sessions_owner.live_owner", lambda: None)

    db_path = tmp_path / "state.db"
    _seed_sqlite_fixture(db_path)

    for extra in ({"older_than": "30", "dry_run": True}, {"older_than": "30", "yes": True}, {"never_active": True, "dry_run": True}):
        rc = sessions_cmd.cmd_sessions(_prune_args(**extra))
        out = capsys.readouterr().out
        assert rc == 0
        assert "Aurora primary mode" in out
        assert str(db_path) in out
        assert "--local-sqlite" in out


def test_cli_sessions_prune_local_sqlite_counts_and_prunes_under_aurora_primary(monkeypatch, tmp_path, capsys):
    """`--local-sqlite` counts and prunes a local SQLite fixture even when HERMES_AURORA_PRIMARY=1 is set."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")

    # Fail loudly if any Aurora HTTP call is attempted during --local-sqlite maintenance.
    def _forbid_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected Aurora HTTP request during --local-sqlite: {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(_forbid_http), base_url="http://aurora.test")
    aurora_sessions.set_http_client_for_tests(client)
    try:
        db_path = tmp_path / "state.db"
        _seed_sqlite_fixture(db_path)

        # Dry run counts & lists old ended sessions, notes pinned + open skipped, deletes nothing.
        rc = sessions_cmd.cmd_sessions(_prune_args(older_than="30", dry_run=True, local_sqlite=True))
        out = capsys.readouterr().out
        assert rc in (None, 0)
        assert "2 session(s) match" in out
        assert "old-ended-1" in out and "old-ended-2" in out
        assert "1 pinned session" in out
        assert "1 open session" in out
        assert "Dry run — nothing deleted." in out
        assert aurora_sessions.is_aurora_primary_enabled() is True

        # Actual prune deletes the 2 old ended sessions and preserves pinned, open, and fresh rows.
        rc = sessions_cmd.cmd_sessions(_prune_args(older_than="30", yes=True, local_sqlite=True))
        out = capsys.readouterr().out
        assert rc in (None, 0)
        assert "Pruned 2 session(s)." in out
        assert aurora_sessions.is_aurora_primary_enabled() is True
        assert aurora_sessions.is_aurora_sessions_enabled() is True

        with aurora_sessions.local_sqlite_override():
            verify_db = SessionDB(db_path=db_path, read_only=True)
            try:
                assert verify_db.get_session("old-ended-1") is None
                assert verify_db.get_session("old-ended-2") is None
                assert verify_db.get_session("old-pinned") is not None
                assert verify_db.get_session("old-open") is not None
                assert verify_db.get_session("fresh-ended") is not None
            finally:
                verify_db.close()
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_cli_sessions_prune_local_sqlite_missing_db_does_not_create_file(monkeypatch, tmp_path, capsys):
    """`--local-sqlite` with no local state.db exits 0 cleanly without creating an empty file."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")

    rc = sessions_cmd.cmd_sessions(_prune_args(older_than="30", dry_run=True, local_sqlite=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "No local SQLite session database" in out
    assert not (tmp_path / "state.db").exists()


def test_local_sqlite_override_reentrant_and_restores_on_exception(monkeypatch):
    """`local_sqlite_override()` nests cleanly and always restores Aurora flags on exit."""
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    assert aurora_sessions.is_aurora_primary_enabled() is True
    assert aurora_sessions.is_aurora_sessions_enabled() is True

    with pytest.raises(RuntimeError, match="boom"):
        with aurora_sessions.local_sqlite_override():
            assert aurora_sessions.is_aurora_primary_enabled() is False
            assert aurora_sessions.is_aurora_sessions_enabled() is False
            with aurora_sessions.local_sqlite_override():
                assert aurora_sessions.is_aurora_primary_enabled() is False
            assert aurora_sessions.is_aurora_primary_enabled() is False
            raise RuntimeError("boom")

    assert aurora_sessions.is_aurora_primary_enabled() is True
    assert aurora_sessions.is_aurora_sessions_enabled() is True


def test_sessions_prune_parser_accepts_local_sqlite():
    """CLI parser exposes `--local-sqlite` on `hermes sessions prune`."""
    parser = argparse.ArgumentParser()
    build_sessions_parser(parser.add_subparsers(dest="command"), cmd_sessions=sessions_cmd.cmd_sessions)
    parsed = parser.parse_args(["sessions", "prune", "--older-than", "30", "--dry-run", "--local-sqlite"])
    assert parsed.sessions_action == "prune"
    assert parsed.older_than == "30"
    assert parsed.dry_run is True
    assert parsed.local_sqlite is True
