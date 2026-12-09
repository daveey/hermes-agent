"""Tests for the HERMES_AURORA_PHYSICAL_OWNER opt-out gate in AuroraBackend."""
from __future__ import annotations

from pathlib import Path

import pytest

from persistence.aurora._backend import AuroraBackend, _PROBE_OK_CACHE
from persistence.aurora._local import AuroraStateMeta
from persistence.aurora._transport import AuroraTransport
from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
from persistence.core.context import ProfileScope


class _StubTransport(AuroraTransport):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self._closed = False
        self._client = None

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:8780"

    def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
        self.calls.append((method, path, dict(query) if query else None))
        if method == "GET" and path == "/v1/sessions":
            return {"sessions": []}
        raise AssertionError(f"Unexpected CP request: {method} {path}")

    def close(self) -> None:
        self._closed = True


@pytest.mark.parametrize("raw_flag", ["0", "false", "NO", " off "])
def test_physical_owner_disabled_uses_legacy_cp_and_local_coordination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_flag: str
) -> None:
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", raw_flag)
    # Disposable homes without a retained physical identity keep legacy I/O.
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    _PROBE_OK_CACHE.clear()
    try:
        assert backend.coordination_owner(scope) is None
        store = backend.open(scope)
        assert store._owner is None
        assert isinstance(store.state_meta, AuroraStateMeta)
        assert store.sessions._ctx.coordination_owner is None

        store.ready()
        assert transport.calls == [("GET", "/v1/sessions", {"profile_name": "default", "limit": 0})]

        rows = store.sessions.list_sessions(
            SessionQuery(order=SessionOrder.LAST_ACTIVE),
            SessionWindow(limit=5, offset=0),
        )
        assert rows == ()
        assert any(method == "GET" and path == "/v1/sessions" for method, path, _ in transport.calls)
        assert not any("/v1/coordination/" in path for _, path, _ in transport.calls)
    finally:
        backend.close()
        assert backend._locals == {}


def test_physical_owner_enabled_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "install_id").write_text("ef08405e74f648ff840c0d10a387843e\n", encoding="utf-8")
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    try:
        owner = backend.coordination_owner(scope)
        assert owner is not None
        assert owner.install_id == "ef08405e74f648ff840c0d10a387843e"
        store = backend.open(scope)
        assert store._owner == owner
        assert store.sessions._ctx.coordination_owner == owner
    finally:
        backend.close()


def test_physical_owner_disabled_via_aurora_cp_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes_cli import aurora_env

    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "aurora-cp.env").write_text(
        "export HERMES_AURORA_PHYSICAL_OWNER=0 # temporary rollback comment\n",
        encoding="utf-8",
    )
    (tmp_path / "install_id").write_text("ef08405e74f648ff840c0d10a387843e\n", encoding="utf-8")
    named_profile = tmp_path / "profiles" / "coder"
    named_profile.mkdir(parents=True)
    aurora_env._ENV_FILE_CACHE.clear()
    default_scope = ProfileScope(profile_dir=tmp_path, name="default")
    named_scope = ProfileScope(profile_dir=named_profile, name="coder")
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    try:
        for scope in (default_scope, named_scope):
            assert backend.coordination_owner(scope) is None
            store = backend.open(scope)
            assert store._owner is None
            assert store.sessions._ctx.coordination_owner is None
            owner = store.sessions.list_sessions.__self__._ctx.coordination_owner
            assert owner is not None
            assert owner.install_id == "ef08405e74f648ff840c0d10a387843e"
            assert owner.profile_home == str(scope.profile_dir)
            assert store.runtime._ctx.coordination_owner is None
    finally:
        backend.close()
        aurora_env._ENV_FILE_CACHE.clear()