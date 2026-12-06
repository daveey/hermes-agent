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
    cp.home.mkdir(parents=True, exist_ok=True)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: aurora\n", encoding="utf-8")
    cp.scope = assembly.profile_scope(home=cp.home)
    assert cp.scope.name == "work"
    return cp.scope


def clear_flags(monkeypatch):
    for flag in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_SESSIONS"):
        monkeypatch.delenv(flag, raising=False)


def test_home_config_selects_remote_without_switching_sibling(physical_control_plane, monkeypatch, no_sqlite):
    cp = physical_control_plane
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


def test_home_selected_cp_failure_never_opens_local_state(physical_control_plane, monkeypatch, no_sqlite):
    cp = physical_control_plane
    clear_flags(monkeypatch)
    scope = configured_home(cp)
    cp.errors[("GET", "/v1/sessions")] = (503, {"detail": "unavailable"})
    assert assembly.storage_health(scope).probe().status == "degraded"
    cp.errors[("POST", "/v1/coordination/runtime/latest")] = (503, {"detail": "unavailable"})
    with pytest.raises(TransientStoreError):
        assembly.open_persistence(scope, eager=True)
    cp.errors.clear()
    with assembly.open_persistence(scope) as store:
        cp.errors[("POST", "/v1/coordination/runtime/sessions/original-cells/records/hydrated/read")] = (503, {"detail": "unavailable"})
        with pytest.raises(TransientStoreError):
            store.sessions.get("missing")
    assert not (cp.home / "state.db").exists()


def test_explicit_copied_file_stays_local_under_home_selection(physical_control_plane, monkeypatch):
    cp = physical_control_plane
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


def test_existing_env_contract_still_wins_over_home_config(physical_control_plane, monkeypatch, no_sqlite):
    cp = physical_control_plane
    configured_home(cp)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    clear_flags(monkeypatch)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    with assembly.open_persistence(cp.scope, eager=True) as store:
        assert store.capabilities.remote
    assert assembly.store_location(cp.scope) is None


def test_current_home_uses_persisted_owner_not_runtime_snapshot(physical_control_plane, monkeypatch, no_sqlite):
    import hermes_cli.config
    import hermes_constants

    cp = physical_control_plane
    clear_flags(monkeypatch)
    configured_home(cp)
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: cp.home)

    def forbidden_config_load():
        pytest.fail("storage probes must not initialize homes or inherit a prompt/runtime snapshot")

    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", forbidden_config_load)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "fixture-token")
    before = sorted(cp.home.rglob("*"))
    with assembly.open_persistence(cp.scope, eager=True) as store:
        assert store.capabilities.remote
    assert assembly.store_location(cp.scope) is None
    assert assembly.storage_health(cp.scope).probe().status == "ok"
    assert not isinstance(assembly.open_store_admin(cp.home / "copied.db"), AdminUnsupported)
    assert sorted(cp.home.rglob("*")) == before
    isolated = cp.home.parent.parent / "isolated-job"
    assert assembly.store_location(ProfileScope(profile_dir=isolated, name="default")) == isolated / "state.db"
    assert not isolated.exists()


def test_home_selected_unreachable_cp_refuses_without_sqlite(physical_control_plane, monkeypatch, no_sqlite):
    cp = physical_control_plane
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


@pytest.mark.parametrize("text", ["[aurora]\n", "persistence: [aurora]\n"])
def test_malformed_owner_config_refuses_instead_of_selecting_sqlite(physical_control_plane, monkeypatch, no_sqlite, text):
    cp = physical_control_plane
    clear_flags(monkeypatch)
    configured_home(cp)
    (cp.home / "config.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="must be a mapping"):
        assembly.store_location(cp.scope)
    with pytest.raises(ValueError, match="must be a mapping"):
        assembly.open_persistence(cp.scope, eager=True)
    assert not (cp.home / "state.db").exists()


def test_unreadable_owner_config_refuses_instead_of_selecting_sqlite(physical_control_plane, monkeypatch, no_sqlite):
    import utils

    cp = physical_control_plane
    clear_flags(monkeypatch)
    configured_home(cp)

    def denied(path):
        raise PermissionError(str(path))

    monkeypatch.setattr(utils, "load_yaml_file_readonly", denied)
    with pytest.raises(PermissionError):
        assembly.storage_health(cp.scope)
    with pytest.raises(PermissionError):
        assembly.open_persistence(cp.scope, eager=True)
    assert not (cp.home / "state.db").exists()
