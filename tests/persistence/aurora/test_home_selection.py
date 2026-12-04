"""A session-only per-home provider selection must not switch sibling homes."""

import sqlite3
import socket

import pytest

import persistence_assembly as assembly
from persistence import ProfileScope, StoreUnavailable, TransientStoreError
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.admin import AdminUnsupported


def configured_home(cp):
    cp.home = cp.home / "profiles" / "work"
    cp.home.mkdir(parents=True)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: aurora\n", encoding="utf-8")
    cp.scope = assembly.profile_scope(home=cp.home)
    assert cp.scope.name == "work"
    return cp.scope


def clear_flags(monkeypatch):
    for flag in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_SESSIONS"):
        monkeypatch.delenv(flag, raising=False)


def test_home_config_selects_remote_without_switching_sibling(control_plane, monkeypatch, no_sqlite):
    cp = control_plane
    clear_flags(monkeypatch)
    scope = configured_home(cp)
    sibling = cp.home.parent / "sibling"
    sibling.mkdir()
    (sibling / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    sibling_scope = ProfileScope(profile_dir=sibling, name="other")
    assert assembly._provider_for_home(sibling) == "sqlite"
    assert assembly.store_location(sibling_scope) == sibling / "state.db"
    assert assembly.store_location(scope) is None
    assert assembly.storage_health(scope).probe().status == "ok"
    with assembly.open_persistence(scope, eager=True) as store:
        assert store.sessions.create(NewSession(session_id="home-selected", source="cli")) == "home-selected"
        assert store.messages.append("home-selected", NewMessage(role="user", content="owned")) == 1
        assert store.sessions.get("home-selected").profile_name == "work"
        assert store.messages.read_transcript("home-selected")[0].content == "owned"
    with assembly.open_persistence_reader(cp.home) as reader:
        assert reader.sessions.get("home-selected").session_id == "home-selected"
    assert isinstance(assembly.open_store_admin(scope), AdminUnsupported)
    assert isinstance(assembly.open_profile_repair(scope, read_only=True), AdminUnsupported)
    assert not (cp.home / "state.db").exists()
    assert not (sibling / "state.db").exists()


def test_home_selected_cp_failure_never_opens_local_state(control_plane, monkeypatch, no_sqlite):
    cp = control_plane
    clear_flags(monkeypatch)
    scope = configured_home(cp)
    cp.errors[("GET", "/v1/sessions")] = (503, {"detail": "unavailable"})
    assert assembly.storage_health(scope).probe().status == "degraded"
    with pytest.raises(TransientStoreError):
        assembly.open_persistence(scope, eager=True)
    cp.errors.clear()
    with assembly.open_persistence(scope) as store:
        cp.errors[("GET", "/v1/sessions/missing")] = (503, {"detail": "unavailable"})
        with pytest.raises(TransientStoreError):
            store.sessions.get("missing")
    assert not (cp.home / "state.db").exists()


def test_explicit_copied_file_stays_local_under_home_selection(control_plane, monkeypatch):
    cp = control_plane
    clear_flags(monkeypatch)
    configured_home(cp)
    # Prepare only a disposable fixture. Explicit file doors are not a runtime fallback.
    local = cp.home / "copy"
    local.mkdir()
    local_scope = ProfileScope(profile_dir=local, name="default")
    with assembly.open_persistence(local_scope, eager=True):
        pass
    (local / "config.yaml").write_text("persistence:\n  provider: aurora\n", encoding="utf-8")
    before = len(cp.calls)
    with assembly.open_persistence_reader(local / "state.db") as reader:
        assert reader.sessions.get("absent") is None
    assert not isinstance(assembly.open_store_admin(local / "state.db"), AdminUnsupported)
    assert len(cp.calls) == before
    with sqlite3.connect(local / "state.db") as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_existing_env_contract_still_wins_over_home_config(control_plane, monkeypatch, no_sqlite):
    cp = control_plane
    configured_home(cp)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    clear_flags(monkeypatch)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    with assembly.open_persistence(cp.scope, eager=True) as store:
        assert store.capabilities.remote
    assert assembly.store_location(cp.scope) is None


def test_current_home_uses_process_config_not_foreign_file(control_plane, monkeypatch, no_sqlite):
    import hermes_cli.config
    import hermes_constants

    cp = control_plane
    clear_flags(monkeypatch)
    configured_home(cp)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: cp.home)
    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", lambda: {"persistence": {"provider": "aurora"}})
    with assembly.open_persistence(cp.scope, eager=True) as store:
        assert store.capabilities.remote
    assert assembly.store_location(cp.scope) is None
    assert not isinstance(assembly.open_store_admin(cp.home / "copied.db"), AdminUnsupported)


def test_home_selected_unreachable_cp_refuses_without_sqlite(control_plane, monkeypatch, no_sqlite):
    cp = control_plane
    clear_flags(monkeypatch)
    configured_home(cp)
    # Reserve the port without listening: a real refused connection, no foreign server race.
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{dead.getsockname()[1]}"
        monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", url)
        monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
        with pytest.raises(StoreUnavailable):
            assembly.open_persistence(cp.scope, eager=True)
    assert not (cp.home / "state.db").exists()
