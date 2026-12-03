"""Logical profile identity survives symlinks; live stores never fall back."""
import sqlite3

import pytest

from hermes_cli import projects_db
from hermes_cli.project_store.aurora import Connection
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tests.hermes_cli.test_projects_aurora import cp_server, home


@pytest.mark.parametrize("linked", [False, True])
def test_profile_identity_and_inherited_settings(home, tmp_path, monkeypatch, cp_server, linked):
    (home / "aurora-cp.env").write_text(
        f"HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL={cp_server}\n"
        "HERMES_AURORA_CP_TOKEN=fixture-only\n"
    )
    for key in ("HERMES_AURORA_CP_URL", "HERMES_AURORA_CP_TOKEN"):
        monkeypatch.delenv(key)
    profile = home / "profiles" / "reviewer"
    profile.parent.mkdir()
    target = tmp_path / "external-profile"
    target.mkdir()
    if linked:
        profile.symlink_to(target, target_is_directory=True)
    else:
        profile.mkdir()
    token = set_hermes_home_override(profile)
    try:
        with projects_db.connect_closing() as conn:
            assert isinstance(conn, Connection)
            assert conn.profile == "reviewer"
            pid = projects_db.create_project(conn, name="reviewer-only")
            assert projects_db.get_project(conn, pid).name == "reviewer-only"
    finally:
        reset_hermes_home_override(token)
    with projects_db.connect_closing() as conn:
        assert projects_db.list_projects(conn) == []
    assert not (profile / "projects.db").exists()
    assert not (home / "projects.db").exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_live_database_symlink_fail_closed(home, tmp_path, monkeypatch, explicit):
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    target = tmp_path / "legacy.db"
    sqlite3.connect(target).close()
    before = (target.stat().st_mtime_ns, target.read_bytes())
    live = home / "projects.db"
    live.symlink_to(target)
    with projects_db.connect_closing(live if explicit else None) as conn:
        assert isinstance(conn, Connection)
        with pytest.raises(sqlite3.OperationalError):
            projects_db.create_project(conn, name="must-not-write")
    assert (target.stat().st_mtime_ns, target.read_bytes()) == before
    assert not list(tmp_path.glob("legacy.db-*"))
    with projects_db.connect_closing(tmp_path / "disposable.db") as conn:
        assert isinstance(conn, sqlite3.Connection)
        pid = projects_db.create_project(conn, name="disposable")
        assert projects_db.get_project(conn, pid).name == "disposable"
