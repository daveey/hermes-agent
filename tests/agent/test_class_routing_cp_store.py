"""Model-routing state served by the Aurora control-plane store (``/v1/stores/model-routing/*``)."""
from __future__ import annotations

import json

import pytest

from agent.class_routing import state as routing_state
from agent.class_routing.policy import ModelRoutingError
from agent.class_routing.state import RoutingState, RoutingStoreError, aurora_routing_config

ROUTES = [
    {"provider": "anthropic", "model": "claude-a", "billing": "subscription", "weight": 1},
    {"provider": "openai-codex", "model": "gpt-a", "billing": "subscription", "weight": 1},
]


class FakeStore:
    """In-memory stand-in for the CP routing endpoints (same dry-run plan + optimistic commit contract)."""

    def __init__(self):
        self.aliases: dict[str, str] = {}
        self.routes: dict[tuple[str, str], dict] = {}
        self.counters: dict[str, int] = {}
        self.calls: list[str] = []
        self.conflicts = 0
        self.on_conflict = None  # callback run when a 409 is injected (a concurrent writer winning)

    def __call__(self, cfg, endpoint, payload):
        self.calls.append(endpoint)
        assert payload["namespace"] == cfg[2]
        return getattr(self, endpoint)(payload)

    def peek(self, body):
        root = self.aliases.get(body["session"])
        return {"metadata": self.routes.get((root, body["level"])) if root else None}

    def allocate(self, body):
        assert body["dry_run"] is True
        sid, parent, level = body["session_id"], body["parent_session_id"], body["level"]
        root: str = self.aliases.get(sid) or (self.aliases.get(parent, parent) if parent else sid)
        previous = self.routes.get((root, level))
        excluded = {tuple(p) for p in body["excluded"]}
        if previous is not None:
            # CP planner (routes/stores.py ``_reusable_route``): reuse only an eligible, non-excluded
            # sticky route; anything else is *replaced* (same-class-failover), never refused server side.
            ident = previous["selected_provider"], previous["selected_model"]
            eligible = any((r["provider"], r["model"]) == ident and r["billing"] == previous["billing_group"]
                           for r in body["candidates"])
            if eligible and ident not in excluded:
                return {"metadata": previous, "changed": sid not in self.aliases, "root": root,
                        "had_existing_route": True, "prev_metadata": previous}
        if not body["candidates"]:
            raise RoutingStoreError(422, f"No eligible {level} routes under billing/capability policy")
        providers = sorted({r["provider"] for r in body["candidates"]})
        pool = json.dumps([body["version"], level, providers])
        pos = self.counters.get(pool, 0)
        provider = providers[pos % len(providers)]
        route = min((r for r in body["candidates"] if r["provider"] == provider), key=lambda r: r["model"])
        meta = {"requested_class": level, "policy_version": body["version"], "selected_provider": provider,
                "selected_model": route["model"], "billing_group": route["billing"],
                "reason": "same-class-failover" if previous else "allocation"}
        return {"metadata": meta, "changed": True, "root": root, "pool": pool, "expected_position": pos,
                "new_position": pos + 1, "had_existing_route": previous is not None, "prev_metadata": previous}

    def commit(self, body):
        if self.conflicts:
            self.conflicts -= 1
            if self.on_conflict is not None:
                self.on_conflict(self)
            raise RoutingStoreError(409, "routing_route_conflict")
        root = body["root"]
        if body["parent_session_id"]:
            self.aliases.setdefault(body["parent_session_id"], root)
        self.aliases.setdefault(body["session_id"], root)
        self.routes[(root, body["level"])] = body["metadata"]
        if body.get("pool"):
            self.counters[body["pool"]] = body["new_position"]
        return {"ok": True}


@pytest.fixture
def cp_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_STORES", "HERMES_AURORA_MODEL_ROUTING",
                "HERMES_AURORA_STORES_FORCE", "HERMES_AURORA_STORE_NAMESPACE", "HERMES_AURORA_CP_URL",
                "HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN",
                "HERMES_CONTROL_PLANE_URL"):
        monkeypatch.delenv(key, raising=False)
    # The pytest guard refuses env files outside a temp HERMES_HOME and live CP URLs; these tests point
    # at a loopback test port, so only the guard's env-file allowance matters here.
    monkeypatch.setattr("hermes_cli.aurora_pytest_guard.env_files_allowed_under_pytest", lambda *a, **k: True)
    routing_state._ENV_FILE_CACHE.clear()
    return home


def write_cp_env(home, text):
    (home / "aurora-cp.env").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("source", ["process", ".env", "aurora-cp.env"])
def test_explicit_cp_url_selects_control_plane_without_opt_in(cp_home, monkeypatch, source):
    if source == "process":
        monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:18780/")
        monkeypatch.setenv("HERMES_AURORA_CP_TOKEN", "tok-example")
    else:
        (cp_home / source).write_text(
            "HERMES_AURORA_CP_URL=http://127.0.0.1:18780/\nHERMES_AURORA_CP_TOKEN=tok-example\n",
            encoding="utf-8",
        )
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") == (
        "http://127.0.0.1:18780", "tok-example", "default")
    assert aurora_routing_config(cp_home / "profiles" / "coach" / "model-routing.sqlite3") == (
        "http://127.0.0.1:18780", "tok-example", "profile:coach")


@pytest.mark.parametrize("selector", ["0", "false", "no", "off"])
def test_explicit_cp_url_preserves_opt_out(cp_home, monkeypatch, selector):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:18780")
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", selector)
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") is None


@pytest.mark.parametrize("url", ["http://127.0.0.1:8780", "https://cp.example.com"])
def test_explicit_cp_url_preserves_pytest_live_guard(cp_home, monkeypatch, url):
    monkeypatch.delenv("HERMES_AURORA_ALLOW_IN_PYTEST", raising=False)
    monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
    path = cp_home / "model-routing.sqlite3"
    assert aurora_routing_config(path) is None
    monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
    assert aurora_routing_config(path) == (url, "", "default")


def test_aurora_cp_env_selects_control_plane_for_live_path(cp_home):
    write_cp_env(cp_home, "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:18780/\n"
                          "HERMES_AURORA_CP_TOKEN=tok-example\n")
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") == (
        "http://127.0.0.1:18780", "tok-example", "default")
    profile = aurora_routing_config(cp_home / "profiles" / "coach" / "model-routing.sqlite3")
    assert profile is not None and profile[2] == "profile:coach"


def test_non_live_path_and_opt_out_have_no_authority(cp_home, monkeypatch, tmp_path):
    write_cp_env(cp_home, "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:18780\n")
    assert aurora_routing_config(tmp_path / "scratch.sqlite3") is None
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", "0")
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") is None


@pytest.mark.parametrize("filename", [".env", "aurora-cp.env"])
@pytest.mark.parametrize("selector", ["0", "1"])
def test_model_routing_selector_from_env_file(cp_home, monkeypatch, filename, selector):
    (cp_home / filename).write_text(
        f"HERMES_AURORA_MODEL_ROUTING={selector}\nHERMES_AURORA_PRIMARY=1\n"
        "HERMES_AURORA_CP_URL=http://127.0.0.1:18780\n", encoding="utf-8")
    path = cp_home / "model-routing.sqlite3"
    assert (aurora_routing_config(path) is not None) == (selector == "1")
    # Process settings take precedence over both file sources.
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", "1" if selector == "0" else "0")
    assert (aurora_routing_config(path) is not None) == (selector == "0")


def test_model_routing_env_file_can_force_nonlive_path(cp_home, tmp_path):
    write_cp_env(cp_home, "HERMES_AURORA_MODEL_ROUTING=1\n"
                          "HERMES_AURORA_CP_URL=http://127.0.0.1:18780\n")
    assert aurora_routing_config(tmp_path / "custom.sqlite3") == (
        "http://127.0.0.1:18780", "", "default")


@pytest.mark.parametrize("url", ["", "   "])
def test_empty_cp_url_does_not_enable_routing(cp_home, monkeypatch, url):
    monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") is None


@pytest.mark.parametrize("selector", ["HERMES_AURORA_PRIMARY", "HERMES_AURORA_STORES"])
def test_legacy_selector_still_enables_default_url(cp_home, monkeypatch, selector):
    monkeypatch.setenv(selector, "1")
    monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
    assert aurora_routing_config(cp_home / "model-routing.sqlite3") == (
        routing_state._DEFAULT_CP_URL, "", "default")


def test_without_cp_url_or_selector_refuses_before_local_io(cp_home):
    write_cp_env(cp_home, "HERMES_AURORA_CP_TOKEN=tok-example\n")
    with pytest.raises(RoutingStoreError, match="requires Aurora"):
        RoutingState(cp_home / "model-routing.sqlite3")
    assert not (cp_home / "model-routing.sqlite3").exists()


@pytest.fixture
def cp_state(cp_home, monkeypatch):
    write_cp_env(cp_home, "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:18780\n")
    store = FakeStore()
    monkeypatch.setattr(routing_state, "_cp_post", store)
    state = RoutingState(cp_home / "model-routing.sqlite3")
    assert state.uses_control_plane
    return state, store, cp_home


def test_cp_allocation_is_sticky_shared_by_lineage_and_writes_no_sqlite(cp_state):
    state, _store, home = cp_state
    prepared = []
    first = state.allocate("root", None, "fast", ROUTES, 1, set(), prepare=prepared.append)
    child = state.allocate("child", "root", "fast", ROUTES, 1, set())
    other = state.allocate("other", None, "fast", ROUTES, 1, set())
    assert prepared == [first]
    assert child == first  # the child joins its parent's lineage: one sticky decision
    assert other["selected_provider"] != first["selected_provider"]  # provider-weighted cycle advanced
    assert state.peek("child", "fast") == first
    assert not (home / "model-routing.sqlite3").exists()


def test_cp_failed_prepare_publishes_nothing(cp_state):
    state, store, _ = cp_state

    def boom(_meta):
        raise RuntimeError("credential not ready")

    with pytest.raises(RuntimeError):
        state.allocate("s1", None, "fast", ROUTES, 1, set(), prepare=boom)
    assert "commit" not in store.calls
    assert state.peek("s1", "fast") is None


def test_cp_commit_conflict_replans(cp_state):
    state, store, _ = cp_state
    store.conflicts = 2
    meta = state.allocate("s1", None, "fast", ROUTES, 1, set())
    assert store.calls.count("allocate") == 3
    assert state.peek("s1", "fast") == meta


def test_cp_excluded_route_fails_over_and_ineligible_sticky_refuses(cp_state):
    state, _, _ = cp_state
    first = state.allocate("s1", None, "fast", ROUTES, 1, set())
    ident = (first["selected_provider"], first["selected_model"])
    moved = state.allocate("s1", None, "fast", ROUTES, 1, {ident})
    assert (moved["selected_provider"], moved["selected_model"]) != ident
    assert moved["reason"] == "same-class-failover"
    survivors = [r for r in ROUTES if (r["provider"], r["model"]) != (moved["selected_provider"],
                                                                     moved["selected_model"])]
    with pytest.raises(ModelRoutingError, match="no longer eligible"):
        state.allocate("s1", None, "fast", survivors, 1, set())


def test_cp_no_candidates_is_a_routing_error(cp_state):
    state, _, _ = cp_state
    with pytest.raises(ModelRoutingError, match="No eligible"):
        state.allocate("s1", None, "fast", [], 1, set())


def test_aux_sticky_peek_reads_control_plane(cp_state, monkeypatch):
    from agent.class_routing import auxiliary

    state, _, home = cp_state
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    meta = state.allocate("aux:owner:compression:class:fast", None, "fast", ROUTES, 1, set())
    assert auxiliary._peek_sticky_route("aux:owner:compression:class:fast", "fast") == (
        meta["selected_provider"], meta["selected_model"])
    assert auxiliary._peek_sticky_route("unknown", "fast") is None


def _route_identity(meta):
    return meta["selected_provider"], meta["selected_model"]


def _without(routes, meta):
    return [r for r in routes if (r["provider"], r["model"]) != _route_identity(meta)]


def test_cp_child_with_missing_alias_cannot_replace_ineligible_parent_sticky_route(cp_state):
    """The CP planner replaces an ineligible sticky route; the SQLite contract refuses it instead."""
    state, store, _ = cp_state
    parent = state.allocate("root", None, "fast", ROUTES, 1, set())
    survivors = _without(ROUTES, parent)
    prepared = []
    calls_before = list(store.calls)
    with pytest.raises(ModelRoutingError, match="no longer eligible"):
        state.allocate("child", "root", "fast", survivors, 1, set(), prepare=prepared.append)
    assert prepared == []
    assert "commit" not in store.calls[len(calls_before):]
    assert state.peek("root", "fast") == parent
    assert "child" not in store.aliases and store.counters == {"[1, \"fast\", [\"anthropic\", \"openai-codex\"]]": 1}


def test_cp_conflict_replan_revalidates_sticky_eligibility_before_prepare(cp_state):
    """A concurrent writer that left the lineage on a no-longer-eligible route must not be replaced on re-plan."""
    state, store, _ = cp_state
    parent = state.allocate("root", None, "fast", ROUTES, 1, set())
    foreign = dict(parent, selected_provider="gone", selected_model="gone-a")

    def concurrent_writer(fake):
        fake.routes[("root", "fast")] = foreign

    store.conflicts = 1
    store.on_conflict = concurrent_writer
    prepared = []
    with pytest.raises(ModelRoutingError, match="no longer eligible"):
        state.allocate("child", "root", "fast", ROUTES, 1, set(), prepare=prepared.append)
    assert len(prepared) == 1  # only the first (eligible) plan reached prepare; the re-plan did not
    assert store.routes[("root", "fast")] == foreign
    assert "child" not in store.aliases


def test_cp_explicit_exclusion_still_fails_over_for_a_new_child(cp_state):
    state, _, _ = cp_state
    parent = state.allocate("root", None, "fast", ROUTES, 1, set())
    moved = state.allocate("child", "root", "fast", ROUTES, 1, {_route_identity(parent)})
    assert _route_identity(moved) != _route_identity(parent)
    assert moved["reason"] == "same-class-failover"
    assert state.peek("root", "fast") == moved


# ---- live namespace / env-file resolution for profile launches -------------------------------------------

@pytest.fixture
def custom_root(tmp_path, monkeypatch):
    """A custom Hermes root (not ~/.hermes) with a ``coach`` profile; env hygiene as in ``cp_home``."""
    root = tmp_path / "custom" / "hermes"
    (root / "profiles" / "coach").mkdir(parents=True)
    for key in ("HERMES_AURORA_PRIMARY", "HERMES_AURORA_STORES", "HERMES_AURORA_MODEL_ROUTING",
                "HERMES_AURORA_STORES_FORCE", "HERMES_AURORA_STORE_NAMESPACE", "HERMES_AURORA_CP_URL",
                "HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN",
                "HERMES_CONTROL_PLANE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("hermes_cli.aurora_pytest_guard.env_files_allowed_under_pytest", lambda *a, **k: True)
    routing_state._ENV_FILE_CACHE.clear()
    return root


@pytest.mark.parametrize("launch", ["root", "profile"])
def test_live_namespace_is_profile_scoped_for_root_and_profile_launches(custom_root, monkeypatch, launch):
    coach = custom_root / "profiles" / "coach"
    monkeypatch.setenv("HERMES_HOME", str(custom_root if launch == "root" else coach))
    (custom_root / "aurora-cp.env").write_text("HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:18780\n")
    assert aurora_routing_config(coach / "model-routing.sqlite3")[2] == "profile:coach"
    assert aurora_routing_config(custom_root / "model-routing.sqlite3")[2] == "default"
    assert aurora_routing_config(custom_root.parent / "elsewhere" / "model-routing.sqlite3") is None
    assert aurora_routing_config(custom_root.parent / "profiles" / "coach" / "model-routing.sqlite3") is None


def test_profile_launch_reads_root_env_and_profile_env_wins(custom_root, monkeypatch):
    coach = custom_root / "profiles" / "coach"
    monkeypatch.setenv("HERMES_HOME", str(coach))
    (custom_root / "aurora-cp.env").write_text(
        "HERMES_AURORA_PRIMARY=1\nHERMES_AURORA_CP_URL=http://127.0.0.1:18780\nHERMES_AURORA_CP_TOKEN=root-token\n")
    state = RoutingState(coach / "model-routing.sqlite3")
    assert state.uses_control_plane
    assert aurora_routing_config(coach / "model-routing.sqlite3") == (
        "http://127.0.0.1:18780", "root-token", "profile:coach")
    (coach / "aurora-cp.env").write_text("HERMES_AURORA_CP_TOKEN=profile-token\n")
    assert aurora_routing_config(coach / "model-routing.sqlite3")[1] == "profile-token"
    assert not (coach / "model-routing.sqlite3").exists()


def test_profile_launch_without_primary_anywhere_stays_on_sqlite(custom_root, monkeypatch):
    coach = custom_root / "profiles" / "coach"
    monkeypatch.setenv("HERMES_HOME", str(coach))
    (custom_root / "aurora-cp.env").write_text("HERMES_AURORA_CP_TOKEN=root-token\n")
    assert aurora_routing_config(coach / "model-routing.sqlite3") is None
