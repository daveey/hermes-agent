"""Web dashboard session/profile readers route to Aurora when HERMES_AURORA_PRIMARY=1."""

from __future__ import annotations

import sqlite3

import persistence_assembly as assembly
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_server_sessions import _open_session_db_at_path, _session_rows
from persistence.conversation.sessions import NewSession


def test_open_session_db_at_path_uses_aurora_without_local_state_db(control_plane, monkeypatch):
    cp = control_plane
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    scope = assembly.profile_scope(home=cp.home)
    with assembly.open_persistence(scope, eager=True) as writer:
        writer.sessions.create(NewSession(session_id="aurora-web-1", source="cli"))

    # Even with no state.db file on disk, browsing opens the remote Aurora reader.
    db_path = cp.home / "state.db"
    assert not db_path.exists()
    reader = _open_session_db_at_path(db_path, read_only=True)
    try:
        rows = _session_rows(reader, limit=10)
    finally:
        reader.close()
    assert [row["id"] for row in rows] == ["aurora-web-1"]


def test_open_session_db_at_path_ignores_stale_state_db_under_aurora(control_plane, monkeypatch):
    cp = control_plane
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    scope = assembly.profile_scope(home=cp.home)
    with assembly.open_persistence(scope, eager=True) as writer:
        writer.sessions.create(NewSession(session_id="aurora-web-2", source="cli"))

    # A stale/legacy state.db on disk (missing modern tables) must not shadow Aurora.
    cp.home.mkdir(parents=True, exist_ok=True)
    stale_db = cp.home / "state.db"
    with sqlite3.connect(stale_db) as conn:
        conn.execute("CREATE TABLE legacy_only (id TEXT)")
        conn.commit()

    reader = _open_session_db_at_path(stale_db, read_only=True)
    try:
        rows = _session_rows(reader, limit=10)
    finally:
        reader.close()
    assert [row["id"] for row in rows] == ["aurora-web-2"]


def test_profiles_router_reads_aurora_store_without_local_file(control_plane, monkeypatch):
    cp = control_plane
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    scope = assembly.profile_scope(home=cp.home)
    with assembly.open_persistence(scope, eager=True) as writer:
        writer.sessions.create(NewSession(session_id="aurora-profile-1", source="cli"))

    errors: list[dict[str, str]] = []
    rows = profiles_router._read_profile_db(
        "default",
        cp.home,
        errors,
        lambda store: _session_rows(store, limit=10),
    )
    assert errors == []
    assert [row["id"] for row in rows] == ["aurora-profile-1"]

