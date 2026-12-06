"""Authoritative target-home config must refuse before any local store acquisition."""

import pytest

import persistence_assembly as assembly
from hermes_cli import config_backend as cb


@pytest.fixture
def owner_home(tmp_path, monkeypatch):
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_SESSIONS"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "owner"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    return home


def test_selected_backend_ownership_beats_local_file(owner_home, monkeypatch):
    calls = []

    class Backend:
        def read_user_doc_readonly(self, home):
            calls.append(home)
            return {"persistence": {"provider": "bogus"}}

    monkeypatch.setattr(cb, "get_config_backend", Backend)
    scope = assembly.profile_scope(home=owner_home)
    with pytest.raises(ValueError, match="unknown persistence provider 'bogus'"):
        assembly.open_persistence(scope, eager=True)
    assert calls == [owner_home]
    assert not (owner_home / "state.db").exists()


def test_backend_selects_aurora_for_exact_target_not_local_yaml(physical_control_plane, monkeypatch, no_sqlite):
    cp = physical_control_plane
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_SESSIONS"):
        monkeypatch.delenv(key, raising=False)
    cp.home.mkdir(parents=True, exist_ok=True)
    (cp.home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    calls = []

    class Backend:
        def read_user_doc_readonly(self, home):
            calls.append(home)
            return {"persistence": {"provider": "aurora" if home == cp.home else "sqlite"}}

    monkeypatch.setattr(cb, "get_config_backend", Backend)
    with assembly.open_persistence(cp.scope, eager=True) as store:
        assert store.capabilities.remote
    sibling = cp.home.parent / "uninitialized"
    assert assembly._provider_for_home(sibling) == "sqlite"
    assert calls == [cp.home, sibling]
    assert not sibling.exists()
    assert not (cp.home / "state.db").exists()


def test_real_unavailable_remote_backend_never_creates_local_store(owner_home, monkeypatch):
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    monkeypatch.delenv("HERMES_CONFIG_INSTANCE_ID", raising=False)
    scope = assembly.profile_scope(home=owner_home)
    with pytest.raises(cb.ConfigBackendUnavailable, match="HERMES_CONFIG_INSTANCE_ID"):
        cb.read_config_doc_readonly(owner_home / "config.yaml")
    with pytest.raises(cb.ConfigBackendUnavailable, match="HERMES_CONFIG_INSTANCE_ID"):
        assembly.open_persistence(scope, eager=True)
    assert not (owner_home / "state.db").exists()


def test_unavailable_owner_is_reported_by_readiness_without_sqlite(owner_home, monkeypatch):
    from gateway.readiness import _probe_state_db

    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    monkeypatch.delenv("HERMES_CONFIG_INSTANCE_ID", raising=False)
    assert _probe_state_db(owner_home) == {
        "status": "unavailable",
        "detail": "store selection refused (ConfigBackendUnavailable)",
    }
    assert not (owner_home / "state.db").exists()
