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


def test_rollback_primary_lifecycle_sends_owner_scope_without_physical_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    calls = []

    class _LifecycleTransport(_StubTransport):
        def request(self, method, path, *, body=None, params=None, **kwargs):
            calls.append((method, path, body))
            if method == "PATCH" and path.endswith("/lifecycle-state"):
                return {"updated": True, "session": {"id": "sess-1", "metadata": {"git_metadata_generation": 3}}}
            return super().request(method, path, body=body, params=params, **kwargs)

    backend = AuroraBackend(transport=_LifecycleTransport())
    try:
        store = backend.open(scope)
        store.sessions.end("sess-1", reason="disconnect")
        patch_calls = [c for c in calls if c[0] == "PATCH" and c[1] == "/v1/sessions/sess-1/lifecycle-state"]
        assert len(patch_calls) == 1
        assert "physical_owner" not in patch_calls[0][2]
        assert patch_calls[0][2]["install_id"] == "a" * 32
        assert patch_calls[0][2]["profile_home"] == str(tmp_path)
    finally:
        backend.close()


def test_rollback_primary_cwd_and_git_use_typed_lifecycle_state_with_owner_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    (tmp_path / "install_id").write_text("a" * 32 + "\n")
    scope = ProfileScope(tmp_path, "default")
    http_calls = []

    class _ObsTransport(_StubTransport):
        def request(self, method, path, *, body=None, params=None, **kwargs):
            http_calls.append((method, path, body))
            if method == "PATCH" and path.endswith("/lifecycle-state"):
                return {"updated": True, "session": {"id": "sess-1", "metadata": {"git_metadata_generation": 3}}}
            return super().request(method, path, body=body, params=params, **kwargs)

    backend = AuroraBackend(transport=_ObsTransport())
    try:
        store = backend.open(scope)
        assert store.sessions.update_cwd("sess-1", "/tmp/work", git_branch="main") == 3
        assert store.sessions.publish_git_metadata("sess-1", "/tmp/work", 3, git_branch="main") is True
        lifecycle_calls = [c for c in http_calls if c[0] == "PATCH" and c[1] == "/v1/sessions/sess-1/lifecycle-state"]
        assert [c[2]["operation"] for c in lifecycle_calls] == ["cwd", "git_metadata"]
        for _, _, body in lifecycle_calls:
            assert "physical_owner" not in body
            assert body["install_id"] == "a" * 32
            assert body["profile_home"] == str(tmp_path)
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
        assert sessions_call["install_id"] == cwds_call["install_id"] == install_id
        assert sessions_call["profile_home"] == cwds_call["profile_home"] == str(tmp_path.resolve())
        assert len(transport.calls) == 2
        assert store.sessions._ctx.coordination_owner is None
        assert store.runtime._ctx.runtime_scope.install_id == install_id
    finally:
        backend.close()


def test_rollback_primary_turn_leases_sync_to_cp_existing_and_precreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.aurora.coordination_cp.profile_graph import EXTRA_TABLES, PROFILE_DOMAINS
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.core.errors import HandoffUnsettled, TurnLeaseLost
    from persistence.core.identity import SessionId
    from tests.persistence.aurora import worker_graph_helpers as helpers

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    monkeypatch.setattr("persistence.aurora.coordination_cp.hygiene.time.time", lambda: 500.0)
    monkeypatch.setattr("persistence.aurora.coordination_cp.hygiene.holder_process_is_dead", lambda _h: False)
    install_id = "c" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    graph_state = helpers.empty()
    for domain in PROFILE_DOMAINS:
        graph_state.setdefault(domain, {})
    for table in EXTRA_TABLES:
        graph_state[table.domain][table.label] = []
    graph_revisions = dict.fromkeys(PROFILE_DOMAINS, 1)

    sessions_db: dict[str, dict] = {
        "sess-existing": {
            "id": "sess-existing",
            "source": "desktop",
            "profile_name": "default",
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {},
        }
    }
    remote_leases: dict[str, dict] = {}
    calls: list[tuple[str, str, dict | None, dict | None]] = []

    class _TurnLeaseTransport(_StubTransport):
        def _apply_patch_changes(self, changes):
            from persistence.aurora._worker_graph_rows import TABLES

            all_tables = (*TABLES, *EXTRA_TABLES)
            for change in changes or ():
                domain, label = change["table"].split(".")
                table = next(t for t in all_tables if (t.domain, t.label) == (domain, label))
                key_fn = lambda r, ks=table.keys: tuple(r[k] for k in ks)
                deleted = {key_fn(r) for r in change["deletes"]}
                rows = [r for r in graph_state[domain][label] if key_fn(r) not in deleted]
                for put_row in change["puts"]:
                    idx = next((i for i, old in enumerate(rows) if key_fn(old) == key_fn(put_row)), len(rows))
                    if idx == len(rows):
                        rows.append(copy.deepcopy(put_row))
                    else:
                        rows[idx] = copy.deepcopy(put_row)
                graph_state[domain][label] = rows

        def _handle_coordination(self, path: str, body, missing):
            if path == "/v1/coordination/runtime/latest":
                return {"epoch": 9, "revision": 1, "instance_id": "gw-hub"}
            if path == "/v1/coordination/worker-graph/pages":
                from hermes_cli.control_plane import ControlPlaneError

                assert missing is not None
                raise missing() from ControlPlaneError("not found", status=404)
            if path == "/v1/coordination/worker-graph/page":
                domain, label = body["table"].split(".")
                start = body["after"] or 0
                rows = graph_state[domain][label][start : start + body["limit"]]
                end = start + len(rows)
                return {
                    "revisions": dict(graph_revisions),
                    "rows": copy.deepcopy(rows),
                    "next": end if end < len(graph_state[domain][label]) else None,
                }
            if path == "/v1/coordination/profile-graph/read":
                return {"revisions": dict(graph_revisions), **copy.deepcopy(graph_state)}
            if path in ("/v1/coordination/profile-graph/replace", "/v1/coordination/worker-graph/patch"):
                if path.endswith("/replace"):
                    for dom in PROFILE_DOMAINS:
                        graph_state[dom] = copy.deepcopy(body[dom])
                else:
                    self._apply_patch_changes(body.get("changes"))
                for dom in PROFILE_DOMAINS:
                    graph_revisions[dom] += 1
                return {"revisions": dict(graph_revisions)}
            raise AssertionError(f"Unexpected coordination request: {path}")

        def _handle_lease(self, method: str, sid: str, tail: list[str], query, body):
            if sid not in sessions_db:
                return None
            if tail == ["turn-lease", "refresh"] and method == "POST":
                cur = remote_leases.get(sid)
                if cur is None or cur["holder"] != body["holder"]:
                    return {"refreshed": False}
                cur["expires_at"] = 2000.0 + float(body["ttl_seconds"])
                return {"refreshed": True, "lease": copy.deepcopy(cur)}
            if method == "POST":
                cur = remote_leases.get(sid)
                holder = body["holder"]
                if cur is not None and cur["holder"] != holder:
                    return {"acquired": False, "lease": copy.deepcopy(cur)}
                remote_leases[sid] = {"holder": holder, "expires_at": 1000.0 + float(body["ttl_seconds"])}
                return {"acquired": True, "lease": copy.deepcopy(remote_leases[sid])}
            if method == "GET":
                cur = remote_leases.get(sid)
                return {"lease": copy.deepcopy(cur), "live": cur is not None}
            cur = remote_leases.get(sid)
            if cur is not None and cur["holder"] == (query or {}).get("holder"):
                del remote_leases[sid]
                return {"released": True}
            return {"released": False}

        def _handle_session_route(self, method: str, sid: str, tail: list[str], query, body, missing):
            if not tail and method == "GET":
                row = sessions_db.get(sid)
                return {"session": copy.deepcopy(row), "lineage_ids": [sid]} if row else None
            if not tail and method == "PUT":
                assert "physical_owner" not in (body or {})
                assert body["install_id"] == install_id
                assert body["profile_home"] == expected_home
                row = {
                    "id": sid,
                    "source": (body or {}).get("source", "desktop"),
                    "profile_name": (body or {}).get("profile_name", "default"),
                    "state_version": 1,
                    "coordination_install_id": install_id,
                    "coordination_profile_home": expected_home,
                    "metadata": dict((body or {}).get("metadata") or {}),
                }
                sessions_db[sid] = row
                return {"session": copy.deepcopy(row)}
            if tail and tail[0] == "turn-lease":
                return self._handle_lease(method, sid, tail, query, body)
            if tail == ["messages"] and method == "POST":
                if sid not in sessions_db:
                    raise missing()
                holder = (body or {}).get("turn_lease_holder")
                cur = remote_leases.get(sid)
                if holder and (cur is None or cur["holder"] != holder):
                    from persistence.core.errors import AuthorityRefusal

                    raise AuthorityRefusal("turn_lease_lost", detail="missing or mismatched CP turn lease")
                return {"message": {"id": 101, "message_uid": (body or {}).get("message_uid") or "m1"}}
            raise AssertionError(f"Unexpected session request: {method} {sid} {tail}")

        def request(self, method: str, path: str, *, query=None, body=None, missing=None, **kwargs):
            q_copy = dict(query) if query else None
            b_copy = copy.deepcopy(body) if isinstance(body, dict) else body
            calls.append((method, path, q_copy, b_copy))
            assert "original-cells" not in path, f"Unexpected condemned route call: {method} {path}"
            if method == "POST" and path.startswith("/v1/coordination/"):
                return self._handle_coordination(path, body, missing)
            if path.startswith("/v1/sessions/"):
                parts = path[len("/v1/sessions/"):].split("/")
                return self._handle_session_route(method, parts[0], parts[1:], query, body, missing)
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_TurnLeaseTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))

        # 1. Existing session: acquires, refreshes, checks settlement, appends, and releases on /v1/sessions/{id}/turn-lease.
        assert store.coordination.try_acquire_turn_lease(
            session_id=SessionId("sess-existing"), holder="holder-1", ttl_seconds=120.0
        ) is True
        assert remote_leases["sess-existing"]["holder"] == "holder-1"
        assert store.coordination.try_acquire_turn_lease(
            session_id=SessionId("sess-existing"), holder="holder-2", ttl_seconds=120.0
        ) is False
        assert store.coordination.turn_lease_expires_at(
            session_id=SessionId("sess-existing"), holder="holder-1"
        ) == 1120.0
        assert store.coordination.refresh_turn_lease(
            session_id=SessionId("sess-existing"), holder="holder-1", ttl_seconds=180.0
        ) is True
        assert store.coordination.turn_lease_expires_at(
            session_id=SessionId("sess-existing"), holder="holder-1"
        ) == 2180.0

        with pytest.raises(HandoffUnsettled) as unsettled:
            store.coordination.check_handoff_settled(session_id=SessionId("sess-existing"))
        assert unsettled.value.reason == "session_busy"

        msg_id = store.messages.append(
            SessionId("sess-existing"),
            NewMessage(role="user", content="hello"),
            turn_lease_holder="holder-1",
        )
        assert int(msg_id) == 101

        with pytest.raises(TurnLeaseLost):
            store.messages.append(
                SessionId("sess-existing"),
                NewMessage(role="user", content="intruder"),
                turn_lease_holder="holder-2",
            )

        store.coordination.release_turn_lease(session_id=SessionId("sess-existing"), holder="holder-1")
        assert "sess-existing" not in remote_leases

        # 2. Pre-creation session: acquires locally + marks pending, then sessions.create syncs to CP before append.
        assert store.coordination.try_acquire_turn_lease(
            session_id=SessionId("sess-pre"), holder="holder-pre", ttl_seconds=90.0
        ) is True
        assert "sess-pre" not in remote_leases
        assert backend.turn_leases(ProfileScope(tmp_path, "default")).is_pending("sess-pre", "holder-pre")

        created = store.sessions.create(NewSession(session_id=SessionId("sess-pre"), source="desktop"))
        assert created == SessionId("sess-pre")
        assert remote_leases["sess-pre"]["holder"] == "holder-pre"
        assert not backend.turn_leases(ProfileScope(tmp_path, "default")).is_pending("sess-pre", "holder-pre")

        msg_id_pre = store.messages.append(
            SessionId("sess-pre"),
            NewMessage(role="assistant", content="first reply"),
            turn_lease_holder="holder-pre",
        )
        assert int(msg_id_pre) == 101

        store.coordination.release_turn_lease(session_id=SessionId("sess-pre"), holder="holder-pre")
        assert "sess-pre" not in remote_leases
    finally:
        backend.close()


def test_rollback_primary_session_and_usage_writes_send_owner_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta, UsageTotalsQuery
    from persistence.core.identity import SessionId

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "d" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    sessions_db: dict[str, dict] = {
        "sess-owned": {
            "id": "sess-owned",
            "source": "desktop",
            "profile_name": "default",
            "title": None,
            "archived": False,
            "message_count": 0,
            "started_at": 100.0,
            "ended_at": None,
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {},
        }
    }
    recorded: list[tuple[str, str, dict | None, dict | None]] = []

    def _assert_owner(payload: dict | None, label: str) -> None:
        assert payload is not None, f"{label} missing payload"
        assert payload.get("install_id") == install_id, f"{label} missing install_id: {payload}"
        assert payload.get("profile_home") == expected_home, f"{label} missing profile_home: {payload}"

    class _OwnerEnforcingTransport(_StubTransport):
        def _patch_row(self, path: str, sid: str, b_copy: dict | None):
            _assert_owner(b_copy, f"PATCH {path}")
            row = sessions_db[sid]
            for k in ("title", "archived", "pinned", "hidden", "model"):
                if k in (b_copy or {}) and b_copy[k] is not None:
                    row[k] = b_copy[k]
            if isinstance((b_copy or {}).get("metadata"), dict):
                row["metadata"] = {**row["metadata"], **b_copy["metadata"]}
            return {"session": copy.deepcopy(row)}

        def _put_row(self, path: str, sid: str, b_copy: dict | None):
            _assert_owner(b_copy, f"PUT {path}")
            row = sessions_db.setdefault(
                sid,
                {
                    "id": sid,
                    "source": (b_copy or {}).get("source", "desktop"),
                    "profile_name": "default",
                    "archived": False,
                    "message_count": 0,
                    "started_at": 100.0,
                    "ended_at": None,
                    "state_version": 1,
                    "coordination_install_id": install_id,
                    "coordination_profile_home": expected_home,
                    "metadata": {},
                },
            )
            if isinstance((b_copy or {}).get("metadata"), dict):
                row["metadata"] = {**row["metadata"], **b_copy["metadata"]}
            return {"session": copy.deepcopy(row)}

        def _handle_session(self, method: str, path: str, sid: str, tail: list[str], q_copy, b_copy):
            if not tail and method == "GET":
                row = sessions_db.get(sid)
                return {"session": copy.deepcopy(row), "lineage_ids": [sid]} if row else None
            if tail == ["admissions"] and method == "GET":
                return {"session_id": sid, "admissions": [], "has_more": False}
            if tail == ["lifecycle-state"] and method == "PATCH":
                _assert_owner(b_copy, f"PATCH {path}")
                return {"updated": True, "session": copy.deepcopy(sessions_db.get(sid))}
            if not tail and method == "PATCH":
                return self._patch_row(path, sid, b_copy)
            if not tail and method == "PUT":
                return self._put_row(path, sid, b_copy)
            if tail == ["usage"] and method == "POST":
                _assert_owner(b_copy, f"POST {path}")
                return {"ok": True}
            if not tail and method == "DELETE":
                assert q_copy is None, f"DELETE {path} expects no query params, got {q_copy}"
                assert b_copy is None, f"DELETE {path} expects no JSON body, got {b_copy}"
                return {"ok": True, "deleted": sessions_db.pop(sid, None) is not None, "session_id": sid}
            raise AssertionError(f"Unexpected session request: {method} {path}")

        def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
            q_copy = dict(query) if query else None
            b_copy = copy.deepcopy(body) if isinstance(body, dict) else body
            recorded.append((method, path, q_copy, b_copy))
            if method == "GET" and path == "/v1/sessions":
                _assert_owner(q_copy, "GET /v1/sessions")
                rows = [] if (q_copy or {}).get("parent_session_id") else [copy.deepcopy(r) for r in sessions_db.values()]
                return {"sessions": rows}
            if method == "GET" and path == "/v1/usage/totals":
                assert "install_id" not in (q_copy or {}) and "profile_home" not in (q_copy or {})
                return {"tokens": 42, "cost_usd": 0.125}
            if method == "DELETE" and path == "/v1/sessions/empty":
                assert b_copy is None
                return {"ok": True, "deleted": 0, "deleted_ids": []}
            if path.startswith("/v1/sessions/"):
                parts = path[len("/v1/sessions/"):].split("/")
                return self._handle_session(method, path, parts[0], parts[1:], q_copy, b_copy)
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_OwnerEnforcingTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        sid = SessionId("sess-owned")

        # Session PATCH / PUT writes (including internal AuroraSessions(ctx) via AuroraMessages.rewrite_pruned_rows)
        change = store.sessions.set_archived(sid, True)
        assert change.changed is True
        store.sessions.set_archived(sid, False)
        store.sessions.touch_activity(sid, 250.0, description="working", provenance="tool")
        store.sessions.set_read(sid, False)
        store.messages.rewrite_pruned_rows(
            sid,
            (),
            model_config_patch={"_context_pruned": True},
        )

        # Usage POST / PATCH writes + GET /v1/usage/totals guard
        store.usage.queue_usage(
            sid,
            UsageDelta(
                tokens=TokenCounts(input_tokens=10, output_tokens=20),
                estimated_cost_usd=0.05,
                api_call_count=1,
                route=BillingRoute(model="claude-sonnet-4-6", billing_provider="anthropic"),
                prompt_cache_clock='{"ttl":"5m"}',
                cost_status="estimated",
                task="title_gen",
            ),
        )
        store.usage.set_billing_route(sid, provider="anthropic", base_url="https://api.anthropic.com")
        totals = store.usage.usage_totals(UsageTotalsQuery())
        assert totals.tokens == 42

        # Delete paths (delete_if_empty, delete_many, delete_empty)
        assert store.sessions.delete_if_empty(sid, media_root="/tmp/media") == (sid,)
        sessions_db["sess-owned-2"] = {
            "id": "sess-owned-2",
            "source": "desktop",
            "profile_name": "default",
            "title": "Second",
            "archived": False,
            "message_count": 2,
            "started_at": 100.0,
            "ended_at": None,
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {},
        }
        del_out = store.sessions.delete_many(
            (SessionId("sess-owned-2"),), skip_guarded=True, media_root="/tmp/media"
        )
        assert del_out.deleted == 1
        assert del_out.removed_ids == (SessionId("sess-owned-2"),)
        assert store.sessions.delete_empty(media_root="/tmp/media") == ()

        assert any(m == "POST" and p == "/v1/sessions/sess-owned/usage" for m, p, _, _ in recorded)
        assert any(m == "PATCH" and p == "/v1/sessions/sess-owned" for m, p, _, _ in recorded)
        assert any(m == "PUT" and p == "/v1/sessions/sess-owned" for m, p, _, _ in recorded)
        assert any(m == "DELETE" and p == "/v1/sessions/sess-owned" for m, p, _, _ in recorded)
        assert any(m == "DELETE" and p == "/v1/sessions/sess-owned-2" for m, p, _, _ in recorded)
    finally:
        backend.close()


def test_rollback_primary_runtime_uses_session_context_for_reads_and_patches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.authority.runtime import Archive, DeleteFootprint, LocalSnapshot
    from persistence.core.identity import SessionId

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "e" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    sessions_db: dict[str, dict] = {
        "sess-rt": {
            "id": "sess-rt",
            "source": "desktop",
            "profile_name": "default",
            "archived": False,
            "message_count": 2,
            "started_at": 100.0,
            "ended_at": None,
            "runtime_revision": 4,
            "runtime_generation": 2,
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {"_frozen_policy": {"mode": "old"}},
        },
        "sess-child": {
            "id": "sess-child",
            "parent_session_id": "sess-rt",
            "source": "subagent",
            "profile_name": "default",
            "archived": False,
            "message_count": 1,
            "started_at": 110.0,
            "ended_at": None,
            "runtime_revision": 0,
            "runtime_generation": 0,
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {},
        },
    }
    settled_admission = {
        "admission_id": "adm-1",
        "seq": 1,
        "principal_id": "user",
        "request_id": "req-1",
        "session_id": "sess-rt",
        "target_session_id": "sess-rt",
        "intent": "queue",
        "status": "terminal",
        "outcome": "completed",
        "owner_epoch": 11,
        "generation": 3,
        "payload": {},
        "created_at": 100.0,
        "updated_at": 105.0,
    }
    recorded: list[tuple[str, str, dict | None, dict | None]] = []

    def _check_owner(payload: dict | None, label: str) -> None:
        assert payload is not None, f"{label} missing payload"
        assert payload.get("install_id") == install_id, f"{label} missing install_id"
        assert payload.get("profile_home") == expected_home, f"{label} missing profile_home"

    class _RuntimeRollbackTransport(_StubTransport):
        def _handle_session(self, method: str, path: str, sid: str, tail: list[str], b_copy: dict | None):
            if not tail and method == "GET":
                row = sessions_db.get(sid)
                return {"session": copy.deepcopy(row), "lineage_ids": [sid]} if row else None
            if tail == ["mutate"] and method == "POST":
                assert "physical_owner" not in (b_copy or {})
                _check_owner(b_copy, path)
                assert (b_copy or {}).get("epoch") == 11
                sessions_db[sid]["runtime_revision"] += 1
                sessions_db[sid]["runtime_generation"] += 1
                return {
                    "revision": sessions_db[sid]["runtime_revision"],
                    "execution_generation": sessions_db[sid]["runtime_generation"],
                }
            if not tail and method == "PATCH":
                _check_owner(b_copy, f"PATCH {path}")
                assert "physical_owner" not in (b_copy or {})
                sessions_db[sid]["metadata"].update((b_copy or {}).get("metadata") or {})
                return {"session": copy.deepcopy(sessions_db[sid])}
            if tail == ["lifecycle-state"] and method == "PATCH":
                _check_owner(b_copy, f"PATCH {path}")
                assert "physical_owner" not in (b_copy or {})
                sessions_db[sid]["ended_at"] = 200.0
                sessions_db[sid]["metadata"]["end_reason"] = (b_copy or {}).get("end_reason")
                return {"updated": True, "session": copy.deepcopy(sessions_db[sid])}
            raise AssertionError(f"Unexpected session request: {method} {path}")

        def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
            q_copy = dict(query) if query else None
            b_copy = copy.deepcopy(body) if isinstance(body, dict) else body
            recorded.append((method, path, q_copy, b_copy))
            assert "original-cells" not in path, f"Condemned original-cells route reached: {method} {path}"
            assert not path.startswith("/v1/coordination/"), path
            if method == "GET" and path == "/v1/runtime/epochs/latest":
                _check_owner(q_copy, path)
                return {"epoch": 11, "instance_id": "gw-rt"}
            if method == "GET" and path == "/v1/admissions/adm-1":
                _check_owner(q_copy, path)
                return {"admission": copy.deepcopy(settled_admission)}
            if method == "GET" and path == "/v1/sessions/sess-rt/admissions":
                _check_owner(q_copy, path)
                return {"admissions": [], "has_more": False, "next_after_seq": None}
            if method == "GET" and path.startswith("/v1/state/session-receipts/"):
                _check_owner(q_copy, path)
                return None
            if method == "GET" and path == "/v1/sessions":
                _check_owner(q_copy, "GET /v1/sessions")
                parent_filter = (q_copy or {}).get("parent_session_id")
                rows = [
                    copy.deepcopy(r)
                    for r in sessions_db.values()
                    if not parent_filter or r.get("parent_session_id") == parent_filter
                ]
                return {"sessions": rows}
            if path.startswith("/v1/sessions/"):
                parts = path[len("/v1/sessions/"):].split("/")
                return self._handle_session(method, path, parts[0], parts[1:], b_copy)
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_RuntimeRollbackTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))

        assert store.runtime.has_mutation_receipt("user", "sess-rt", "req-arch") is False
        assert store.runtime.retired_session("sess-rt") is False
        assert store.runtime.expiring_retirements(["sess-rt"]) == set()
        assert store.runtime.policy_picks("sess-rt") == set()
        assert store.runtime.deferred_pick("sess-rt") is None
        assert store.runtime.viewer_close("sess-rt") is None
        assert store.runtime.viewer_closes() == []

        snap = store.runtime.prepare_mutation(
            11,
            principal_id="user",
            session_id="sess-rt",
            request_id="req-arch",
            expected_revision=4,
            command=Archive(archived=True),
        )
        assert isinstance(snap, LocalSnapshot) and snap.target_revision == 4

        new_gen = store.runtime.commit_refreshed_policy(
            11,
            session_id="sess-rt",
            old={"mode": "old"},
            new={"mode": "new"},
            generation=2,
        )
        assert new_gen == 3
        assert sessions_db["sess-rt"]["metadata"]["_frozen_policy"] == {"mode": "new"}

        footprint = store.runtime.delete_footprint(SessionId("sess-rt"), owner=None)
        assert footprint == DeleteFootprint(
            targets=(SessionId("sess-rt"),),
            children=(SessionId("sess-child"),),
        )

        assert store.runtime.end_after_settlement(
            11,
            session_id="sess-rt",
            admission_id="adm-1",
            generation=3,
            admission_epoch=11,
            reason="settled",
        ) is True
        sessions_db["sess-rt"]["ended_at"] = None

        assert store.runtime.end_unless_ledger_busy(
            "sess-rt", session_key="sess-rt", end_reason="idle"
        ) is True
        assert sessions_db["sess-rt"]["metadata"]["end_reason"] == "idle"
    finally:
        backend.close()


def test_rollback_primary_sessions_create_and_bindings_reserve_use_typed_owner_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.authority.bindings import NewSessionBinding, local_session_id
    from persistence.conversation.sessions import NewSession
    from persistence.core.errors import AuthorityRefusal
    from persistence.core.identity import SessionId

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "f" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    sessions_db: dict[str, dict] = {
        "foreign-prof": {
            "id": "foreign-prof",
            "source": "cli",
            "profile_name": "coder",
            "state_version": 1,
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "metadata": {},
        }
    }
    receipts_db: dict[str, str] = {}
    calls: list[tuple[str, str, dict | None, dict | None]] = []

    class _TypedCreateTransport(_StubTransport):
        def _upsert(self, sid: str, body: dict, *, keep_creation: bool) -> dict:
            assert "physical_owner" not in body, f"Unexpected physical_owner on PUT {sid}: {body}"
            assert body.get("install_id") == install_id
            assert body.get("profile_home") == expected_home
            existing = sessions_db.get(sid)
            meta = copy.deepcopy(existing["metadata"]) if existing else {}
            incoming_meta = copy.deepcopy(body.get("metadata") or {})
            if keep_creation and "model_config" in meta and "model_config" in incoming_meta:
                incoming_meta.pop("model_config")
            meta.update(incoming_meta)
            row = {
                "id": sid,
                "source": body.get("source") or (existing or {}).get("source", "desktop"),
                "profile_name": body.get("profile_name") or (existing or {}).get("profile_name", "default"),
                "model": body.get("model"),
                "cwd": body.get("cwd"),
                "started_at": body.get("started_at", 1700000000.0),
                "ended_at": None,
                "state_version": ((existing or {}).get("state_version", 0) + 1),
                "coordination_install_id": install_id,
                "coordination_profile_home": expected_home,
                "metadata": meta,
            }
            sessions_db[sid] = row
            return {"session": copy.deepcopy(row)}

        def _handle_receipts(self, method: str, sid: str, body: dict | None, query: dict | None):
            owner_payload = query if method == "GET" else body
            assert (owner_payload or {}).get("install_id") == install_id
            assert (owner_payload or {}).get("profile_home") == expected_home
            if method == "GET":
                raw = receipts_db.get(sid)
                return {"receipt": raw} if raw is not None else None
            if method == "PUT":
                raw = (body or {})["receipt"]
                created = sid not in receipts_db
                receipts_db[sid] = raw
                return {"receipt": raw, "created": created}
            raise AssertionError(f"Unexpected receipt request: {method} {sid}")

        def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
            q_copy = dict(query) if query else None
            b_copy = copy.deepcopy(body) if isinstance(body, dict) else body
            calls.append((method, path, q_copy, b_copy))
            assert "original-cells" not in path, f"Condemned original-cells call: {method} {path}"
            assert not path.startswith("/v1/coordination/"), f"Unexpected coordination call: {method} {path}"
            if path.startswith("/v1/state/session-receipts/"):
                sid = path[len("/v1/state/session-receipts/"):]
                return self._handle_receipts(method, sid, b_copy, q_copy)
            if path.startswith("/v1/sessions/"):
                parts = path[len("/v1/sessions/"):].split("/")
                sid, tail = parts[0], parts[1:]
                if not tail and method == "GET":
                    row = sessions_db.get(sid)
                    return {"session": copy.deepcopy(row), "lineage_ids": [sid]} if row else None
                if not tail and method == "PUT":
                    return self._upsert(sid, b_copy or {}, keep_creation=False)
                if tail == ["ensure"] and method == "PUT":
                    return self._upsert(sid, b_copy or {}, keep_creation=True)
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_TypedCreateTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))

        # 1. store.sessions.create uses typed GET + PUT /v1/sessions/{id} with (install_id, profile_home).
        created = store.sessions.create(
            NewSession(session_id=SessionId("sess-new-typed"), source="desktop", cwd="/srv/repo")
        )
        assert created == SessionId("sess-new-typed")
        assert sessions_db["sess-new-typed"]["cwd"] == "/srv/repo"

        with pytest.raises(AuthorityRefusal) as exc_info:
            store.sessions.create(NewSession(session_id=SessionId("foreign-prof"), source="cli"))
        assert exc_info.value.reason == "permission_denied"

        # 2. store.bindings.reserve + relational_local_receipt (+ New Chat RPC path) uses typed /ensure + GET.
        local_sid = local_session_id(expected_home, "local-operator", "req-new-chat")
        route = f"agent:main:local:dm:{local_sid}"
        binding = NewSessionBinding(
            profile_id=expected_home,
            principal_id="local-operator",
            request_id="req-new-chat",
            session_id=local_sid,
            route=route,
            created_source="gui",
            entry={
                "session_id": str(local_sid),
                "session_key": route,
                "created_at": "2026-12-11T00:00:00+00:00",
                "updated_at": "2026-12-11T00:00:00+00:00",
                "origin": {"platform": "local", "chat_id": str(local_sid), "user_id": "local-operator"},
            },
            policy={"source": "local", "cwd": "/srv/repo", "model": "claude-sonnet-4-6", "request_json": "{}"},
        )
        reserved = store.bindings.reserve(epoch=5, binding=binding, client_request={}, owner=None)
        assert reserved.created is True
        assert reserved.binding.session_id == local_sid

        saved_binding, rec, raw_receipt, is_typed = store.bindings.relational_local_receipt(local_sid, epoch=5)
        assert saved_binding.session_id == local_sid
        assert rec.session_id == local_sid
        assert rec.created_source == "gui"
        assert is_typed is False
        assert raw_receipt == receipts_db[str(local_sid)]
        assert store.bindings.handoff_head(local_sid) == (local_sid, local_sid)

        assert any(m == "PUT" and p == "/v1/sessions/sess-new-typed" for m, p, _, _ in calls)
        assert any(m == "PUT" and p == f"/v1/sessions/{local_sid}/ensure" for m, p, _, _ in calls)
    finally:
        backend.close()


def test_physical_owner_enabled_sessions_create_retains_physical_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from persistence.conversation.sessions import NewSession
    from persistence.core.identity import SessionId

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "1")
    install_id = "9" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")
    put_bodies: list[dict] = []

    class _PhysicalCreateTransport(_StubTransport):
        def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
            if method == "POST" and path == "/v1/coordination/runtime/latest":
                return {"epoch": 7, "revision": 1, "instance_id": "gw-phys"}
            if method == "PUT" and path == "/v1/sessions/sess-phys":
                put_bodies.append(dict(body or {}))
                return {"session": {"id": "sess-phys", "state_version": 1}}
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_PhysicalCreateTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        assert store._physical_readers is True
        assert store.sessions.create(NewSession(session_id=SessionId("sess-phys"), source="cli")) == SessionId("sess-phys")
        assert len(put_bodies) == 1
        assert put_bodies[0]["physical_owner"] == {
            "install_id": install_id,
            "profile_home": expected_home,
            "epoch": 7,
        }
    finally:
        backend.close()


def test_rollback_primary_worker_executions_fence_on_typed_runtime_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.aurora._worker_graph_rows import DOMAINS, TABLES
    from persistence.core.errors import FenceStale
    from persistence.core.identity import SessionId
    from persistence.workers.executions import WorkerExecutionId, WorkerTurnLease
    from tests.persistence.aurora import worker_graph_helpers as helpers

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "1" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    graph_state = helpers.empty()
    graph_state["authority"]["epochs"] = [{"singleton": 1, "epoch": 733, "instance_id": "old-physical"}]
    graph_revisions = dict.fromkeys(DOMAINS, 1)

    class _WorkerEpochTransport(_StubTransport):
        def _apply_patch(self, changes):
            for change in changes or ():
                domain, label = change["table"].split(".")
                table = next(t for t in TABLES if (t.domain, t.label) == (domain, label))
                key_fn = lambda r, ks=table.keys: tuple(r[k] for k in ks)
                deleted = {key_fn(r) for r in change["deletes"]}
                rows = [r for r in graph_state[domain][label] if key_fn(r) not in deleted]
                for put_row in change["puts"]:
                    idx = next((i for i, old in enumerate(rows) if key_fn(old) == key_fn(put_row)), len(rows))
                    if idx == len(rows):
                        rows.append(copy.deepcopy(put_row))
                    else:
                        rows[idx] = copy.deepcopy(put_row)
                graph_state[domain][label] = rows

        def _handle_coord(self, path: str, body: dict, missing):
            if path == "/v1/coordination/worker-graph/pages":
                from hermes_cli.control_plane import ControlPlaneError

                assert missing is not None
                raise missing() from ControlPlaneError("not found", status=404)
            if path == "/v1/coordination/worker-graph/page":
                domain, label = body["table"].split(".")
                start = body["after"] or 0
                rows = graph_state[domain][label][start : start + body["limit"]]
                end = start + len(rows)
                return {
                    "revisions": dict(graph_revisions),
                    "rows": copy.deepcopy(rows),
                    "next": end if end < len(graph_state[domain][label]) else None,
                }
            if path == "/v1/coordination/worker-graph/patch":
                self._apply_patch(body.get("changes"))
                for dom in DOMAINS:
                    graph_revisions[dom] += 1
                return {"revisions": dict(graph_revisions)}
            raise AssertionError(f"Unexpected coordination request: {path}")

        def request(self, method: str, path: str, *, query=None, body=None, missing=None, **kwargs):
            if method == "GET" and path == "/v1/runtime/epochs/latest":
                assert (query or {}).get("install_id") == install_id
                assert (query or {}).get("profile_home") == expected_home
                return {"epoch": 2891, "instance_id": "gw-typed"}
            if method == "POST" and path.startswith("/v1/coordination/"):
                return self._handle_coord(path, body or {}, missing)
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    backend = AuroraBackend(transport=_WorkerEpochTransport())
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        eid = WorkerExecutionId("exec-1")
        sid = SessionId("sess-1")
        secret = "s" * 24

        with pytest.raises(FenceStale):
            store.worker_executions.register(
                epoch=2890, execution_id=eid, session_id=sid, generation=0, kind="compute", adoption_secret=secret,
            )

        reg = store.worker_executions.register(
            epoch=2891, execution_id=eid, session_id=sid, generation=0, kind="compute", adoption_secret=secret,
        )
        assert int(reg.owner_epoch) == 2891

        adopted = store.worker_executions.adopt(
            epoch=2891, execution_id=eid, session_id=sid, generation=0, adoption_secret=secret,
        )
        assert int(adopted.owner_epoch) == 2891

        assert store.worker_executions.acquire_turn_lease(
            epoch=2891,
            execution_id=eid,
            session_id=sid,
            generation=0,
            sequence=1,
            lease=WorkerTurnLease(holder="worker-1", ttl_seconds=60.0),
        ) is True

        store.worker_executions.finish(
            epoch=2891, execution_id=eid, session_id=sid, generation=0, sequence=2,
        )

        assert graph_state["authority"]["epochs"] == [
            {"singleton": 1, "epoch": 733, "instance_id": "old-physical"}
        ]
        assert graph_state["workers"]["executions"][0]["owner_epoch"] == 2891
        assert graph_state["workers"]["executions"][0]["status"] == "terminal"
    finally:
        backend.close()


def test_rollback_primary_relational_adoption_sends_typed_epoch_while_physical_omits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    import json
    from persistence.aurora.coordination_cp.relational_adoption import AdoptionCut
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.authority.bindings import local_session_id

    install_id = "2" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")
    owner = Owner(install_id, expected_home)
    root_sid = local_session_id(expected_home, "owner", "req-adopt")
    route = f"agent:main:local:dm:{root_sid}"

    base_receipt = {
        "profile_id": expected_home,
        "principal_id": "owner",
        "request_id": "req-adopt",
        "session_id": str(root_sid),
        "route": route,
        "policy": {"source": "cli", "request_json": "{}"},
        "entry": {
            "session_id": str(root_sid),
            "session_key": route,
            "created_at": "2026-12-11T00:00:00+00:00",
            "updated_at": "2026-12-11T00:00:00+00:00",
            "origin": {"platform": "local", "chat_id": str(root_sid), "user_id": "owner"},
        },
    }
    rows = [
        {
            "id": sid,
            "parent_session_id": parent,
            "source": "cli",
            "coordination_install_id": install_id,
            "coordination_profile_home": expected_home,
            "runtime_revision": 3,
            "started_at": "2026-12-11T00:00:00+00:00",
            "ended_at": "2026-12-11T00:01:00+00:00" if parent is None else None,
            "metadata": {
                "session_key": route,
                "chat_id": str(root_sid),
                "user_id": "owner",
                "end_reason": "compression" if parent is None else None,
            },
        }
        for sid, parent in ((str(root_sid), None), ("child-tip", str(root_sid)))
    ]

    def _run_mode(physical_flag: str, epoch_val: int) -> list[dict]:
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
        monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", physical_flag)
        state = {"receipt": json.dumps(base_receipt), "adopted": None}
        adoption_bodies: list[dict] = []

        class _AdoptTransport(_StubTransport):
            def request(self, method: str, path: str, *, query=None, body=None, **kwargs):
                if method == "GET" and path == "/v1/runtime/epochs/latest":
                    return {"epoch": epoch_val, "instance_id": "gw-typed"}
                if method == "GET" and path == f"/v1/state/session-receipts/{root_sid}":
                    return {"receipt": state["receipt"]}
                if method == "POST" and path.endswith("/adoption/read"):
                    adoption_bodies.append(copy.deepcopy(body or {}))
                    return {
                        "source": {
                            "receipt": state["receipt"],
                            "adopted_lineage": state["adopted"],
                            "sessions": copy.deepcopy(rows),
                        },
                        "cut": "b" * 64,
                    }
                if method == "POST" and path.endswith("/adoption"):
                    adoption_bodies.append(copy.deepcopy(body or {}))
                    cut = AdoptionCut.decode(
                        {
                            "source": {
                                "receipt": state["receipt"],
                                "adopted_lineage": state["adopted"],
                                "sessions": copy.deepcopy(rows),
                            },
                            "cut": "b" * 64,
                        },
                        owner,
                        str(root_sid),
                    )
                    state["receipt"] = cut.proposed
                    state["adopted"] = [str(root_sid), "child-tip"]
                    return {"receipt": cut.proposed, "target_session_id": "child-tip", "runtime_revision": 4}
                raise AssertionError(f"Unexpected CP request: {method} {path}")

        backend = AuroraBackend(transport=_AdoptTransport())
        try:
            store = backend.open(ProfileScope(tmp_path, "default"))
            due = store.bindings.relational_compression_due(root_sid, epoch=epoch_val)
            assert due is not None
            store.bindings.adopt_untracked_compression(epoch=epoch_val, session_id=root_sid, expected=due)
            if physical_flag == "0":
                saved, rec, _, is_typed = store.bindings.relational_local_receipt(root_sid)
                assert saved.current_target == "child-tip"
                assert str(rec.session_id) == "child-tip"
                assert is_typed is True
        finally:
            backend.close()
        return adoption_bodies

    rollback_bodies = _run_mode("0", 2891)
    assert len(rollback_bodies) == 4  # due read, adopt read, adopt write, local_receipt(epoch=None) read
    assert all(b.get("typed_epoch") is True and b.get("epoch") == 2891 for b in rollback_bodies)

    physical_bodies = _run_mode("1", 733)
    assert len(physical_bodies) == 3
    assert all("typed_epoch" not in b and b.get("epoch") == 733 for b in physical_bodies)


def test_rollback_primary_bind_api_and_hosted_rooms_fence_on_typed_runtime_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import copy
    from persistence.aurora._worker_graph_rows import DOMAINS, TABLES
    from persistence.aurora.coordination_cp.hosted_graph import HOSTED_DOMAINS
    from persistence.authority.bindings import NewApiBinding
    from persistence.core.errors import FenceStale
    from persistence.core.identity import SessionId
    from persistence.gateway.hosted_rooms import HostedMemberGuard, HostedOwnerClaim
    from tests.persistence.aurora import test_cp_hosted_graph as hosted_helpers
    from tests.persistence.aurora import worker_graph_helpers as helpers

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_PHYSICAL_OWNER", "0")
    install_id = "3" * 32
    expected_home = str(tmp_path.resolve())
    (tmp_path / "install_id").write_text(install_id + "\n", encoding="utf-8")

    worker_state = helpers.empty()
    worker_state["authority"]["epochs"] = [{"singleton": 1, "epoch": 733, "instance_id": "old-physical"}]
    worker_revs = dict.fromkeys(DOMAINS, 1)

    hosted_state = hosted_helpers.profile()
    hosted_state["authority"]["epochs"] = [{"singleton": 1, "epoch": 733, "instance_id": "old-physical"}]
    hosted_state["revisions"] = dict.fromkeys(HOSTED_DOMAINS, 1)

    class _ApiAndHostedTransport(_StubTransport):
        def _patch_worker_graph(self, changes):
            for change in changes or ():
                domain, label = change["table"].split(".")
                table = next(t for t in TABLES if (t.domain, t.label) == (domain, label))
                key_fn = lambda r, ks=table.keys: tuple(r[k] for k in ks)
                deleted = {key_fn(r) for r in change["deletes"]}
                rows = [r for r in worker_state[domain][label] if key_fn(r) not in deleted]
                for put_row in change["puts"]:
                    idx = next((i for i, old in enumerate(rows) if key_fn(old) == key_fn(put_row)), len(rows))
                    if idx == len(rows):
                        rows.append(copy.deepcopy(put_row))
                    else:
                        rows[idx] = copy.deepcopy(put_row)
                worker_state[domain][label] = rows

        def _handle_worker_coord(self, path: str, body: dict, missing):
            if path == "/v1/coordination/worker-graph/pages":
                from hermes_cli.control_plane import ControlPlaneError

                assert missing is not None
                raise missing() from ControlPlaneError("not found", status=404)
            if path == "/v1/coordination/worker-graph/page":
                domain, label = body["table"].split(".")
                start = body["after"] or 0
                rows = worker_state[domain][label][start : start + body["limit"]]
                end = start + len(rows)
                return {
                    "revisions": dict(worker_revs),
                    "rows": copy.deepcopy(rows),
                    "next": end if end < len(worker_state[domain][label]) else None,
                }
            if path == "/v1/coordination/worker-graph/patch":
                self._patch_worker_graph(body.get("changes"))
                for dom in DOMAINS:
                    worker_revs[dom] += 1
                return {"revisions": dict(worker_revs)}
            raise AssertionError(f"Unexpected worker coordination request: {path}")

        def _handle_hosted_coord(self, path: str, body: dict):
            if path == "/v1/coordination/hosted-graph/read":
                return {
                    "revisions": dict(hosted_state["revisions"]),
                    **{dom: copy.deepcopy(hosted_state[dom]) for dom in HOSTED_DOMAINS},
                }
            if path == "/v1/coordination/hosted-graph/replace":
                for dom in HOSTED_DOMAINS:
                    hosted_state[dom] = copy.deepcopy(body[dom])
                    hosted_state["revisions"][dom] += 1
                return {"revisions": dict(hosted_state["revisions"])}
            raise AssertionError(f"Unexpected hosted coordination request: {path}")

        def request(self, method: str, path: str, *, query=None, body=None, missing=None, **kwargs):
            if method == "GET" and path == "/v1/runtime/epochs/latest":
                assert (query or {}).get("install_id") == install_id
                assert (query or {}).get("profile_home") == expected_home
                return {"epoch": 2891, "instance_id": "gw-typed"}
            if method == "POST" and path.startswith("/v1/coordination/worker-graph/"):
                return self._handle_worker_coord(path, body or {}, missing)
            if method == "POST" and path.startswith("/v1/coordination/hosted-graph/"):
                return self._handle_hosted_coord(path, body or {})
            raise AssertionError(f"Unexpected CP request: {method} {path}")

    transport = _ApiAndHostedTransport()
    backend = AuroraBackend(transport=transport)
    ro_backend = AuroraBackend(transport=transport, read_only=True)
    try:
        store = backend.open(ProfileScope(tmp_path, "default"))
        ro_store = ro_backend.open(ProfileScope(tmp_path, "default"))

        # 1. store.bindings.bind_api (/v1/chat/completions & /v1/responses)
        api_sid = SessionId("api-sess-1")
        entry = {
            "session_id": str(api_sid),
            "session_key": "agent:main:api:api-sess-1",
            "created_at": "2026-12-11T00:00:00+00:00",
            "updated_at": "2026-12-11T00:00:00+00:00",
            "origin": {"user_id": "api-user"},
        }
        api_binding = NewApiBinding(
            session_id=api_sid,
            route="agent:main:api:api-sess-1",
            storage_source="api_server",
            title=None,
            declared_key="decl-1",
            caller_key=None,
            origin={"user_id": "api-user"},
            entry=entry,
            receipt={
                "profile_id": expected_home,
                "session_id": str(api_sid),
                "route": "agent:main:api:api-sess-1",
                "entry": entry,
                "storage_source": "api_server",
                "declared_key": "decl-1",
            },
            started_at=100.0,
        )
        with pytest.raises(FenceStale):
            store.bindings.bind_api(epoch=2890, binding=api_binding)

        store.bindings.bind_api(epoch=2891, binding=api_binding)
        assert worker_state["authority"]["epochs"] == [
            {"singleton": 1, "epoch": 733, "instance_id": "old-physical"}
        ]
        assert any(r["session_id"] == "api-sess-1" for r in worker_state["authority"]["targets"])

        # 2. store.hosted_rooms (create_room w/ owner claim, claim_owner, bind_transport, label_room_session, read-only member_authorized)
        with pytest.raises(FenceStale):
            store.hosted_rooms.create_room(
                placement="profile",
                room_id="room-1",
                name="Design Sync",
                members=[{"member_id": "default", "display_name": "Default", "profile": "default"}],
                authority_gateway_id="gw-1",
                owner=HostedOwnerClaim(epoch=2890, actor="owner-a", rule=None),
                now=100.0,
            )

        created = store.hosted_rooms.create_room(
            placement="profile",
            room_id="room-1",
            name="Design Sync",
            members=[{"member_id": "default", "display_name": "Default", "profile": "default"}],
            authority_gateway_id="gw-1",
            owner=HostedOwnerClaim(epoch=2891, actor="owner-a", rule=None),
            now=100.0,
        )
        assert created["room_id"] == "room-1"
        store.hosted_rooms.claim_owner(epoch=2891, room_id="room-1", actor="owner-a", owner=None)
        store.hosted_rooms.bind_transport(epoch=2891, session_id="room-sess-1", binding="bind-1")
        store.hosted_rooms.label_room_session(epoch=2891, session_id="room-sess-1", title="Room 1")

        guard = HostedMemberGuard(
            room_id="room-1",
            owner="owner-a",
            gateway_id="gw-1",
            authority_epoch=1,
            member_id="default",
            profile="default",
            home_current=True,
        )
        with pytest.raises(FenceStale):
            ro_store.hosted_rooms.member_authorized(guard, epoch=2890, operation="submit")
        assert ro_store.hosted_rooms.member_authorized(guard, epoch=2891, operation="submit") is True
        assert hosted_state["authority"]["epochs"] == [
            {"singleton": 1, "epoch": 733, "instance_id": "old-physical"}
        ]
    finally:
        backend.close()
