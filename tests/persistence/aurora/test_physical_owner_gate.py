"""Tests for the HERMES_AURORA_PHYSICAL_OWNER fail-safe cutover gate in AuroraBackend."""
from __future__ import annotations

from pathlib import Path

import pytest

from persistence.aurora._backend import AuroraBackend, _PROBE_OK_CACHE
from persistence.core.errors import CapabilityUnsupported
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
def test_physical_owner_disabled_never_falls_back_to_local_coordination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_flag: str
) -> None:
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", raw_flag)
    # Remote label reads remain available, but retired local domains refuse.
    (tmp_path / "install_id").write_text("ef08405e74f648ff840c0d10a387843e\n", encoding="utf-8")
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    _PROBE_OK_CACHE.clear()
    try:
        assert backend.coordination_owner(scope) is None
        store = backend.open(scope)
        assert store._owner is None
        with pytest.raises(CapabilityUnsupported):
            store.state_meta.get("key")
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
        assert not (tmp_path / "aurora-coordination.db").exists()


@pytest.mark.parametrize("profile", ["default", "coder"])
def test_rollback_primary_webhook_recovery_uses_labelled_session_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    home = tmp_path if profile == "default" else tmp_path / "profiles" / profile
    home.mkdir(parents=True, exist_ok=True)
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(home, profile))
        assert store.admissions._ctx.coordination_owner is None
        assert store._owner is None
        assert store.admissions._ctx.runtime_scope.install_id == 'a' * 32
        assert store.admissions._ctx.runtime_scope.profile_home == str(home)
        assert store.admissions.unfinalized_webhook_admissions() == []
        assert len(transport.calls) == 1
        method, path, query = transport.calls[0]
        assert (method, path) == ("GET", "/v1/sessions")
        assert query is not None
        assert query["profile_name"] == profile
        assert query["sources"] == "webhook"
        assert query["archived"] == "include"
        assert not any("/v1/coordination/" in path for _, path, _ in transport.calls)
    finally:
        backend.close()


def test_explicit_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "1")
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
    finally:
        backend.close()
        aurora_env._ENV_FILE_CACHE.clear()

@pytest.mark.parametrize("mode", ["unset", "on", "off", "missing_route", "unavailable"])
@pytest.mark.parametrize("primary", [False, True])
def test_cp_policy_controls_ordinary_assembly(tmp_path, monkeypatch, mode, primary):
    from persistence.aurora import home_cutover
    from persistence.core.errors import StoreUnavailable

    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1" if primary else "0")
    monkeypatch.setattr(home_cutover, "hostname", lambda: "Worker-A")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    transport = _StubTransport()
    original_request = transport.request

    def request(method, path, *, query=None, **kwargs):
        if path == "/v1/hosts/Worker-A/home-cutover-policy":
            transport.calls.append((method, path, query))
            assert method == "GET"
            assert query == {"profile_home": str(tmp_path)}
            if mode == "unavailable":
                raise StoreUnavailable("offline")
            if mode == "missing_route":
                return None
            return {"host": "Worker-A", "profile_home": str(tmp_path),
                    "physical_owner": mode == "on", "configured": mode != "unset",
                    "revision": 0 if mode == "unset" else 1, "updated_at": None}
        return original_request(method, path, query=query, **kwargs)

    monkeypatch.setattr(transport, "request", request)
    backend = AuroraBackend(transport=transport)
    try:
        owner = backend.coordination_owner(scope)
        store = backend.open(scope)
        assert (owner is not None) == (mode == "on")
        assert store._owner == owner
        assert store._physical_readers == (mode == "on")
        assert store.sessions._ctx.coordination_owner == (owner if mode == "on" else None)
        assert store.runtime._ctx.coordination_owner == owner
        if primary:
            control_owner = store.bindings._ctx.coordination_owner
            assert control_owner is not None
            assert control_owner.install_id == 'a' * 32
            assert control_owner.profile_home == str(tmp_path)
            if mode != "on":
                assert store.runtime._ctx.runtime_scope == control_owner
        if mode != "on":
            with pytest.raises(CapabilityUnsupported):
                store.state_meta.get("key")
        assert transport.calls == [("GET", "/v1/hosts/Worker-A/home-cutover-policy",
                                    {"profile_home": str(tmp_path)})]
        assert not (tmp_path / "state.db").exists()
        assert not (tmp_path / "aurora-coordination.db").exists()
    finally:
        backend.close()


@pytest.mark.parametrize('profile', ['default', 'coder'])
def test_ephemeral_home_runtime_authority_without_reader_cutover(tmp_path, monkeypatch, profile):
    from persistence.aurora import home_cutover

    root = tmp_path / '.hermes'
    home = root if profile == 'default' else root / 'profiles' / profile
    home.mkdir(parents=True)
    (root / 'install_id').write_text('a' * 32 + '\n')
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    monkeypatch.setattr(home_cutover, 'hostname', lambda: 'Worker-A')
    calls = []

    def request(method, path, *, query=None, body=None, **kwargs):
        calls.append((method, path, query, body))
        if path == '/v1/hosts/Worker-A/home-cutover-policy':
            assert method == 'GET'
            assert query == {'profile_home': str(home)}
            return {'configured': False, 'physical_owner': False, 'revision': 0}
        assert method == 'POST'
        assert body == {'profile_name': profile, 'instance_id': 'ephemeral-gateway',
                        'install_id': 'a' * 32, 'profile_home': str(home)}
        assert path == '/v1/runtime/epochs'
        return {'epoch': 1, 'revision': 1, 'instance_id': body['instance_id']}

    transport = _StubTransport()
    monkeypatch.setattr(transport, 'request', request)
    backend = AuroraBackend(transport=transport)
    try:
        scope = ProfileScope(home, profile)
        store = backend.open(scope)
        assert store.runtime._ctx.coordination_owner is None
        owner = store.runtime._ctx.runtime_scope
        assert owner is not None
        assert owner.install_id == 'a' * 32 and owner.profile_home == str(home)
        assert backend.coordination_owner(scope) is None
        assert store.admissions._ctx.coordination_owner is None
        assert store.admissions._ctx.runtime_scope == owner
        with pytest.raises(CapabilityUnsupported):
            store.bindings.receipt('logical')
        assert not store._physical_readers
        assert store.sessions._ctx.coordination_owner is None
        assert store.messages._ctx.coordination_owner is None
        assert store.runtime.begin_epoch(instance_id='ephemeral-gateway') == 1
        assert [path for _, path, _, _ in calls] == [
            '/v1/hosts/Worker-A/home-cutover-policy',
            '/v1/runtime/epochs',
        ]
        assert not (root / 'state.db').exists()
    finally:
        backend.close()


@pytest.mark.parametrize('profile', ['default', 'coder'])
def test_worker_isolated_home_retains_prepared_physical_owner_when_env_stripped(tmp_path, monkeypatch, profile):
    from gateway.run_bootstrap import WORKER_ISOLATED_RUN_MARKER, WORKER_ISOLATED_RUN_PAYLOAD

    root = tmp_path / 'slot' / '.hermes'
    home = root if profile == 'default' else root / 'profiles' / profile
    home.mkdir(parents=True)
    (root / 'install_id').write_text('b' * 32 + '\n')
    (root / WORKER_ISOLATED_RUN_MARKER).write_bytes(WORKER_ISOLATED_RUN_PAYLOAD)
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    transport = _StubTransport()  # Any /home-cutover-policy HTTP query fails this test.
    backend = AuroraBackend(transport=transport)
    try:
        scope = ProfileScope(home, profile)
        store = backend.open(scope)
        owner = backend.coordination_owner(scope)
        assert owner is not None and owner.install_id == 'b' * 32
        assert store._physical_readers
        assert store.runtime._ctx.coordination_owner == owner
        assert store.admissions._ctx.coordination_owner == owner
        assert store.bindings._ctx.coordination_owner == owner
        assert store.coordination._ctx.coordination_owner == owner
        assert store.state_meta is not None
        assert store.worker_executions is not None
        assert transport.calls == []
    finally:
        backend.close()


@pytest.mark.parametrize('flag', ['HERMES_AURORA_PRIMARY', 'HERMES_AURORA_PHYSICAL_OWNER'])
@pytest.mark.parametrize('raw', ['0', 'false', 'off'])
@pytest.mark.parametrize('source', ['process', 'root_file', 'profile_file'])
def test_runtime_authority_fallback_honors_explicit_opt_out(tmp_path, monkeypatch, flag, raw, source):
    from persistence.aurora import home_cutover

    home = tmp_path / 'profiles' / 'coder'
    home.mkdir(parents=True)
    (tmp_path / 'install_id').write_text('a' * 32 + '\n')
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_AURORA_PRIMARY', raising=False)
    monkeypatch.delenv('HERMES_AURORA_PHYSICAL_OWNER', raising=False)
    monkeypatch.setattr(home_cutover, 'hostname', lambda: 'Worker-A')
    if source == 'process':
        monkeypatch.setenv(flag, raw)
    else:
        target = tmp_path if source == 'root_file' else home
        (target / 'aurora-cp.env').write_text(f'{flag}={raw}\n')
    transport = _StubTransport()
    monkeypatch.setattr(transport, 'request', lambda *a, **k: {'configured': False})
    backend = AuroraBackend(transport=transport)
    try:
        scope = ProfileScope(home, 'coder')
        store = backend.open(scope)
        assert backend.coordination_owner(scope) is None
        assert store.runtime._ctx.coordination_owner is None
        assert store.admissions._ctx.coordination_owner is None
        assert store.sessions._ctx.coordination_owner is None
    finally:
        backend.close()


@pytest.mark.parametrize("field,value", [
    ("physical_owner", "true"), ("physical_owner", 1), ("configured", False),
    ("configured", 1), ("revision", 0), ("revision", True), ("revision", "1"),
    ("host", "worker-a"), ("profile_home", "/another-home"),
])
def test_malformed_or_foreign_policy_stays_off(tmp_path, monkeypatch, field, value):
    from persistence.aurora import home_cutover

    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.setattr(home_cutover, "hostname", lambda: "Worker-A")
    policy = {"host": "Worker-A", "profile_home": str(tmp_path),
              "physical_owner": True, "configured": True, "revision": 1}
    policy[field] = value
    transport = _StubTransport()
    monkeypatch.setattr(transport, "request", lambda *a, **k: policy)
    assert not home_cutover.physical_owner_enabled(transport, ProfileScope(tmp_path, "default"))


@pytest.mark.parametrize("raw", ["1", "TRUE", " yes ", "on", "0", "false", "typo"])
def test_explicit_override_does_not_read_cp(tmp_path, monkeypatch, raw):
    from persistence.aurora import home_cutover

    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", raw)
    transport = _StubTransport()  # Any HTTP request fails this test.
    enabled = home_cutover.physical_owner_enabled(transport, ProfileScope(tmp_path, "default"))
    assert enabled == (raw.strip().lower() in {"1", "true", "yes", "on"})
    assert transport.calls == []


def test_exact_home_keys_and_backend_lifetime_pin(tmp_path, monkeypatch):
    from persistence.aurora import home_cutover

    monkeypatch.delenv("HERMES_AURORA_PHYSICAL_OWNER", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(home_cutover, "hostname", lambda: "Worker/A")
    homes = [tmp_path / ".hermes", tmp_path / ".bb-hermes", tmp_path / "profiles" / "coder"]
    calls = []
    desired = True

    def request(method, path, *, query):
        calls.append((method, path, query))
        return {"host": "Worker/A", "profile_home": query["profile_home"],
                "configured": True, "physical_owner": desired, "revision": 1}

    transport = _StubTransport()
    monkeypatch.setattr(transport, "request", request)
    backend = AuroraBackend(transport=transport)
    try:
        scopes = [ProfileScope(home, "default") for home in homes]
        assert backend.physical_owner_enabled(scopes[0])
        desired = False
        assert backend.physical_owner_enabled(scopes[0])
        assert not backend.physical_owner_enabled(scopes[1])
        assert not backend.physical_owner_enabled(scopes[2])
        assert calls == [("GET", "/v1/hosts/Worker%2FA/home-cutover-policy",
                          {"profile_home": str(home)}) for home in homes]
    finally:
        backend.close()


def test_rollback_primary_binds_hosted_rooms_repositories(tmp_path, monkeypatch):
    from persistence.aurora._base import UnsupportedRepository

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    transport = _StubTransport()
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(scope)
        assert store._physical_readers is False
        assert type(store.usage).__name__ == "AuroraUsage"
        for name in (
            "hosted_rooms",
            "hosted_room_peers",
            "hosted_room_replicas",
            "hosted_room_driver",
            "hosted_room_policy",
            "hosted_room_attachments",
        ):
            repo = getattr(store, name)
            assert not isinstance(repo, UnsupportedRepository), f"{name} must be bound in primary rollback mode"
        with pytest.raises(CapabilityUnsupported):
            store.state_meta.get("key")
    finally:
        backend.close()


def test_physical_primary_lifecycle_sends_physical_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "1")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    calls = []

    class _LifecycleTransport(_StubTransport):
        def request(self, method, path, *, body=None, params=None, **kwargs):
            calls.append((method, path, body))
            if method == "POST" and path == "/v1/coordination/runtime/latest":
                return {"epoch": 7, "revision": 1, "instance_id": "gw-1"}
            if method == "PATCH" and path.endswith("/lifecycle-state"):
                return {"updated": True, "session": {"identity": {"id": "sess-1"}}}
            return super().request(method, path, body=body, params=params, **kwargs)

    backend = AuroraBackend(transport=_LifecycleTransport())
    try:
        store = backend.open(scope)
        store.sessions.end("sess-1", reason="disconnect")
        patch_calls = [c for c in calls if c[0] == "PATCH" and c[1] == "/v1/sessions/sess-1/lifecycle-state"]
        assert len(patch_calls) == 1
        assert patch_calls[0][2]["physical_owner"] == {
            "install_id": "a" * 32,
            "profile_home": str(tmp_path),
            "epoch": 7,
        }
    finally:
        backend.close()


def test_physical_primary_cwd_and_git_use_session_observations(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "1")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    obs_calls = []
    http_calls = []

    class _ObsTransport(_StubTransport):
        def request(self, method, path, *, body=None, params=None, **kwargs):
            http_calls.append((method, path, body))
            if method == "POST" and path == "/v1/coordination/runtime/latest":
                return {"epoch": 7, "revision": 1, "instance_id": "gw-1"}
            return super().request(method, path, body=body, params=params, **kwargs)

    from persistence.aurora.coordination_cp import session_observations

    def _fake_cwd(ctx, session_id, cwd, git_branch, git_repo_root, replace_git_meta):
        obs_calls.append(("cwd", ctx.coordination_owner, session_id, cwd))
        return 3

    def _fake_git(ctx, session_id, cwd, generation, git_branch, git_repo_root):
        obs_calls.append(("git", ctx.coordination_owner, session_id, cwd, generation))
        return True

    monkeypatch.setattr(session_observations, "cwd", _fake_cwd)
    monkeypatch.setattr(session_observations, "git", _fake_git)

    backend = AuroraBackend(transport=_ObsTransport())
    try:
        store = backend.open(scope)
        assert store.sessions.update_cwd("sess-1", "/tmp/work", git_branch="main") == 3
        assert store.sessions.publish_git_metadata("sess-1", "/tmp/work", 3, git_branch="main") is True
        assert [c[0] for c in obs_calls] == ["cwd", "git"]
        assert all(c[1] is not None for c in obs_calls)
        assert not [c for c in http_calls if c[0] == "PATCH" and c[1].endswith("/lifecycle-state")]
    finally:
        backend.close()


def test_typed_primary_session_listing_and_cwds_never_use_physical_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "b" * 32
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    class _ListingTransport(_StubTransport):
        def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
            self.calls.append((method, path, dict(query) if query else None))
            if method == "GET" and path == "/v1/sessions":
                return {"sessions": []}
            if method == "GET" and path == "/v1/sessions/cwds":
                return {"cwds": []}
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    transport = _ListingTransport()
    backend = AuroraBackend(transport=transport)
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        assert store.sessions.list_sessions(
            SessionQuery(order=SessionOrder.LAST_ACTIVE),
            SessionWindow(limit=5, offset=0),
        ) == ()
        assert store.sessions.distinct_session_cwds() == ()
        sessions_call = next(q for m, p, q in transport.calls if m == "GET" and p == "/v1/sessions")
        cwds_call = next(q for m, p, q in transport.calls if m == "GET" and p == "/v1/sessions/cwds")
        assert sessions_call["profile_name"] == "default"
        assert cwds_call["profile_name"] == "default"
        assert len(transport.calls) == 2
        assert store.sessions._ctx.coordination_owner is None
        assert store.runtime._ctx.runtime_scope.install_id == install_id
    finally:
        backend.close()
