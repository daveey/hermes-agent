"""Web dashboard session/profile readers route to Aurora when HERMES_AURORA_PRIMARY=1."""

from __future__ import annotations

import json
import sqlite3

import persistence_assembly as assembly
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_server_sessions import _open_session_db_at_path, _session_rows
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence.sqlite.conversation._store.local import POLICY_PREFIX


def test_open_session_db_at_path_uses_aurora_without_local_state_db(physical_control_plane, monkeypatch):
    cp = physical_control_plane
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


def test_open_session_db_at_path_ignores_stale_state_db_under_aurora(physical_control_plane, monkeypatch):
    cp = physical_control_plane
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


def test_profiles_router_reads_aurora_store_without_local_file(physical_control_plane, monkeypatch):
    cp = physical_control_plane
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


def test_bindings_fallback_reads_legacy_coordination_state_meta(legacy_local_store, control_plane):
    store = legacy_local_store
    cp = control_plane
    legacy_payload = json.dumps({
        "session_id": "legacy-sess-1",
        "profile_id": "work",
        "principal_id": "user:legacy",
        "request_id": "req-1",
        "route": {"platform": "local", "chat_id": "cli"},
        "entry": {"session_id": "legacy-sess-1"},
        "policy": {"source": "cli", "cwd": "/tmp", "model": "m", "toolsets": []},
        "lineage": ["legacy-sess-1"],
    })
    # AuroraStateMeta stores JSON-encoded strings in coordination(namespace='state_meta').
    store.state_meta.set(POLICY_PREFIX + "legacy-sess-1", legacy_payload)

    assert SessionId("legacy-sess-1") in store.bindings.local_session_ids()
    receipt = store.bindings.receipt(SessionId("legacy-sess-1"))
    assert receipt.session_id == SessionId("legacy-sess-1")
    assert receipt.principal_id == "user:legacy"
    assert any(lin.owner == SessionId("legacy-sess-1") for lin in store.bindings.list_lineages())

    # A row in state_meta takes precedence over coordination for the same session.
    modern_payload = json.dumps({
        "session_id": "legacy-sess-1",
        "profile_id": "work",
        "principal_id": "user:modern",
        "request_id": "req-2",
        "route": {"platform": "local", "chat_id": "cli"},
        "entry": {"session_id": "legacy-sess-1"},
        "policy": {"source": "cli", "cwd": "/tmp", "model": "m", "toolsets": []},
        "lineage": ["legacy-sess-1"],
    })
    with sqlite3.connect(cp.home / "aurora-coordination.db") as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            (POLICY_PREFIX + "legacy-sess-1", modern_payload),
        )
        conn.commit()
    assert store.bindings.receipt(SessionId("legacy-sess-1")).principal_id == "user:modern"
