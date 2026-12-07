"""Tests that quick state snapshots skip frozen local kanban.db when Aurora Kanban is active."""
import sqlite3
from pathlib import Path


def _seed_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: test\n", encoding="utf-8")
    conn = sqlite3.connect(str(home / "kanban.db"))
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    board_dir = home / "kanban" / "boards" / "ops"
    board_dir.mkdir(parents=True, exist_ok=True)
    bconn = sqlite3.connect(str(board_dir / "kanban.db"))
    bconn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
    bconn.commit()
    bconn.close()


def test_quick_snapshot_skips_kanban_db_when_aurora_kanban_enabled_in_env(tmp_path, monkeypatch):
    from hermes_cli.backup import _QUICK_SNAPSHOTS_DIR, create_quick_snapshot

    home = tmp_path / ".hermes"
    _seed_home(home)
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    snap_id = create_quick_snapshot(label="pre-update", hermes_home=home)
    assert snap_id is not None
    snap_dir = home / _QUICK_SNAPSHOTS_DIR / snap_id
    assert (snap_dir / "config.yaml").is_file()
    assert not (snap_dir / "kanban.db").exists()
    assert not (snap_dir / "kanban").exists()


def test_quick_snapshot_skips_kanban_db_when_aurora_kanban_enabled_in_aurora_cp_env(tmp_path, monkeypatch):
    from hermes_cli.backup import _QUICK_SNAPSHOTS_DIR, create_quick_snapshot

    monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    home = tmp_path / ".hermes"
    _seed_home(home)
    (home / "aurora-cp.env").write_text("HERMES_AURORA_KANBAN=true\n", encoding="utf-8")
    snap_id = create_quick_snapshot(label="pre-update", hermes_home=home)
    assert snap_id is not None
    snap_dir = home / _QUICK_SNAPSHOTS_DIR / snap_id
    assert (snap_dir / "config.yaml").is_file()
    assert not (snap_dir / "kanban.db").exists()
    assert not (snap_dir / "kanban").exists()


def test_quick_snapshot_skips_kanban_db_for_named_profile_inheriting_root_aurora_env(tmp_path, monkeypatch):
    from hermes_cli.backup import _QUICK_SNAPSHOTS_DIR, create_quick_snapshot

    monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    root = tmp_path / ".hermes"
    root.mkdir(parents=True)
    (root / "aurora-cp.env").write_text("HERMES_AURORA_KANBAN=1\n", encoding="utf-8")
    profile_home = root / "profiles" / "worker"
    _seed_home(profile_home)
    snap_id = create_quick_snapshot(label="pre-update", hermes_home=profile_home)
    assert snap_id is not None
    snap_dir = profile_home / _QUICK_SNAPSHOTS_DIR / snap_id
    assert (snap_dir / "config.yaml").is_file()
    assert not (snap_dir / "kanban.db").exists()
    assert not (snap_dir / "kanban").exists()


def test_quick_snapshot_includes_kanban_db_when_aurora_kanban_disabled(tmp_path, monkeypatch):
    from hermes_cli.backup import _QUICK_SNAPSHOTS_DIR, create_quick_snapshot

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "0")
    home = tmp_path / ".hermes"
    _seed_home(home)
    snap_id = create_quick_snapshot(label="pre-update", hermes_home=home)
    assert snap_id is not None
    snap_dir = home / _QUICK_SNAPSHOTS_DIR / snap_id
    assert (snap_dir / "kanban.db").is_file()
    assert (snap_dir / "kanban" / "boards" / "ops" / "kanban.db").is_file()
