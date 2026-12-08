"""Latency and stale-while-revalidate (SWR) regression guards for core web_server GET routes.

Verifies:
1. ``SWRCache`` unit invariants:
   - Fresh hit returns in <50ms without re-invoking ``fn``.
   - Stale hit returns in <50ms while ``fn`` sleeps 0.35s, triggers a single
     deduplicated background refresh, and updates the cached value once done.
   - Generation-counter race protection: an in-flight background refresh or cold
     compute started before ``invalidate()`` cannot overwrite post-mutation state.
   - Cold-miss per-key coalescing (concurrent callers on the same key run ``fn`` once;
     unrelated keys do not block each other).
   - LRU eviction at ``max_entries`` (bounded memory).
   - ``should_cache`` predicate suppresses caching of error payloads.
2. All 6 slow core GET endpoints are wired through ``SWRCache`` with the expected
   TTLs and respond in <100ms on stale-while-revalidate when their backing fetcher
   sleeps 0.35s:
   - ``GET /api/profiles/projects/tree`` (15s fresh / 300s stale)
   - ``GET /api/profiles/sessions`` (10s fresh / 180s stale)
   - ``GET /api/cron/jobs`` (10s fresh / 180s stale)
   - ``GET /api/analytics/usage`` (30s fresh / 600s stale)
   - ``GET /api/analytics/models`` (30s fresh / 600s stale)
   - ``GET /api/sessions/stats`` (30s fresh / 600s stale)
"""

from __future__ import annotations

import threading
import time
from contextlib import closing
from typing import Any

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from hermes_cli.swr_cache import SWRCache


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._now += seconds
            return self._now


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ── SWRCache unit tests ──────────────────────────────────────────────────────


def test_swr_fresh_hit_is_instant_and_skips_recompute():
    clock = _FakeClock()
    cache = SWRCache(fresh_ttl_s=10.0, stale_ttl_s=60.0, max_entries=8, clock=clock, name="unit_fresh")
    calls = 0

    def slow_fn():
        nonlocal calls
        calls += 1
        time.sleep(0.15)  # health: allow HX013 -- simulated slow backing fetcher to verify <50ms SWR fresh hit
        return {"v": calls}

    first = cache.get_or_compute("k1", slow_fn)
    assert first == {"v": 1}
    assert calls == 1

    # Fresh hit must return in <50ms without calling slow_fn again.
    clock.advance(5.0)
    t0 = time.monotonic()
    second = cache.get_or_compute("k1", slow_fn)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert second == {"v": 1}
    assert calls == 1
    assert elapsed_ms < 50.0, f"fresh hit took {elapsed_ms:.1f}ms (expected <50ms)"

    # Deep-copy isolation: mutating returned dict does not poison cache.
    second["v"] = 999
    assert cache.get_or_compute("k1", slow_fn) == {"v": 1}


def test_swr_stale_hit_returns_immediately_and_refreshes_in_background():
    clock = _FakeClock()
    cache = SWRCache(fresh_ttl_s=10.0, stale_ttl_s=180.0, max_entries=8, clock=clock, name="unit_stale")
    calls = 0
    call_lock = threading.Lock()

    def slow_fn():
        with call_lock:
            nonlocal calls
            calls += 1
            n = calls
        if n > 1:
            time.sleep(0.35)  # health: allow HX013 -- simulated slow backing fetcher to verify <100ms SWR response
        return {"v": n}

    assert cache.get_or_compute("k1", slow_fn) == {"v": 1}
    assert calls == 1

    # Move into stale window.
    clock.advance(15.0)

    # First stale hit returns immediately (<50ms) and triggers background refresh.
    t0 = time.monotonic()
    stale_val = cache.get_or_compute("k1", slow_fn)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert stale_val == {"v": 1}
    assert elapsed_ms < 50.0, f"stale hit took {elapsed_ms:.1f}ms (expected <50ms)"

    # Second concurrent stale hit deduplicates (no second refresh thread).
    t1 = time.monotonic()
    stale_val_2 = cache.get_or_compute("k1", slow_fn)
    assert stale_val_2 == {"v": 1}
    assert (time.monotonic() - t1) * 1000.0 < 50.0

    # Once background refresh completes, subsequent hit serves v=2.
    assert _wait_until(lambda: cache.get_or_compute("k1", slow_fn) == {"v": 2}, timeout=2.0)
    assert calls == 2


def test_swr_generation_guard_discards_inflight_refresh_after_invalidate():
    clock = _FakeClock()
    cache = SWRCache(fresh_ttl_s=10.0, stale_ttl_s=180.0, max_entries=8, clock=clock, name="unit_gen")

    refresh_started = threading.Event()
    allow_refresh_finish = threading.Event()
    refresh_done = threading.Event()

    def initial_fn():
        return {"state": "before_mutation"}

    def slow_stale_refresh():
        refresh_started.set()
        allow_refresh_finish.wait(timeout=3.0)
        try:
            return {"state": "stale_inflight_payload"}
        finally:
            refresh_done.set()

    def post_mutation_fn():
        return {"state": "after_mutation"}

    assert cache.get_or_compute("k1", initial_fn) == {"state": "before_mutation"}

    # Enter stale window and kick off a slow background refresh.
    clock.advance(20.0)
    assert cache.get_or_compute("k1", slow_stale_refresh) == {"state": "before_mutation"}
    assert refresh_started.wait(timeout=1.0)

    # Mutation happens while refresh is in flight -> invalidate() bumps generation.
    gen_before = cache.generation
    gen_after = cache.invalidate()
    assert gen_after > gen_before

    # Populate cache with post-mutation value before the old refresh finishes.
    assert cache.get_or_compute("k1", post_mutation_fn) == {"state": "after_mutation"}

    # Let the old pre-invalidation background refresh finish; it MUST be discarded.
    allow_refresh_finish.set()
    assert refresh_done.wait(timeout=2.0)
    assert _wait_until(lambda: cache.stats()["refreshing"] == 0, timeout=1.0)

    # Cache still holds post-mutation state, NOT stale_inflight_payload.
    assert cache.get_or_compute("k1", post_mutation_fn) == {"state": "after_mutation"}


def test_swr_cold_miss_coalesces_same_key_without_blocking_other_keys():
    clock = _FakeClock()
    cache = SWRCache(fresh_ttl_s=10.0, stale_ttl_s=60.0, max_entries=8, clock=clock, name="unit_coalesce")
    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def slow_k1():
        with calls_lock:
            nonlocal calls
            calls += 1
        entered.set()
        release.wait(timeout=2.0)
        return {"key": "k1", "calls": calls}

    results: list[Any] = []
    threads = [
        threading.Thread(target=lambda: results.append(cache.get_or_compute("k1", slow_k1)))
        for _ in range(4)
    ]
    for t in threads:
        t.start()

    assert entered.wait(timeout=1.0)

    # Unrelated key k2 must NOT be blocked by k1's cold compute.
    t0 = time.monotonic()
    assert cache.get_or_compute("k2", lambda: {"key": "k2"}) == {"key": "k2"}
    assert (time.monotonic() - t0) * 1000.0 < 50.0

    release.set()
    for t in threads:
        t.join(timeout=2.0)

    assert len(results) == 4
    assert calls == 1
    assert all(r == {"key": "k1", "calls": 1} for r in results)


def test_swr_lru_eviction_at_max_entries():
    clock = _FakeClock()
    cache = SWRCache(fresh_ttl_s=60.0, stale_ttl_s=300.0, max_entries=3, clock=clock, name="unit_lru")
    calls: dict[str, int] = {}

    def fetch(key: str):
        calls[key] = calls.get(key, 0) + 1
        return {"key": key, "n": calls[key]}

    cache.get_or_compute("a", lambda: fetch("a"))
    cache.get_or_compute("b", lambda: fetch("b"))
    cache.get_or_compute("c", lambda: fetch("c"))
    assert len(cache) == 3

    # Touch "a" so "b" becomes the least-recently-used entry.
    assert cache.get_or_compute("a", lambda: fetch("a")) == {"key": "a", "n": 1}

    # Inserting "d" evicts "b", keeping "a", "c", "d".
    cache.get_or_compute("d", lambda: fetch("d"))
    assert len(cache) == 3

    assert cache.get_or_compute("a", lambda: fetch("a")) == {"key": "a", "n": 1}
    assert cache.get_or_compute("c", lambda: fetch("c")) == {"key": "c", "n": 1}
    assert cache.get_or_compute("d", lambda: fetch("d")) == {"key": "d", "n": 1}
    # "b" was evicted so it recomputes.
    assert cache.get_or_compute("b", lambda: fetch("b")) == {"key": "b", "n": 2}
    assert len(cache) == 3


def test_swr_should_cache_suppresses_error_payloads():
    clock = _FakeClock()
    cache = SWRCache(
        fresh_ttl_s=60.0,
        stale_ttl_s=300.0,
        max_entries=8,
        should_cache=lambda r: not r.get("errors"),
        clock=clock,
        name="unit_errors",
    )
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"sessions": [], "errors": [{"profile": "default", "error": "busy"}]}
        return {"sessions": [{"id": "s1"}], "errors": []}

    first = cache.get_or_compute("k", flaky)
    assert first["errors"]
    assert len(cache) == 0

    second = cache.get_or_compute("k", flaky)
    assert second == {"sessions": [{"id": "s1"}], "errors": []}
    assert len(cache) == 1
    assert calls == 2


# ── End-to-end SWR latency guards for all 6 slow core GET endpoints ──────────


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_DISABLE_SWR_CACHE", raising=False)

    from hermes_cli.web_routers import analytics, cron, profiles, sessions
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    # Ensure caching is active and clean before/after each test.
    monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    for c in (
        profiles._PROJECTS_TREE_SWR_CACHE,
        profiles._PROFILES_SESSIONS_SWR_CACHE,
        cron._CRON_JOBS_SWR_CACHE,
        analytics._USAGE_ANALYTICS_SWR_CACHE,
        analytics._MODELS_ANALYTICS_SWR_CACHE,
        sessions._SESSION_STATS_SWR_CACHE,
    ):
        c.invalidate()

    with closing(TestClient(app, raise_server_exceptions=True)) as tc:
        tc.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
        yield tc

    for c in (
        profiles._PROJECTS_TREE_SWR_CACHE,
        profiles._PROFILES_SESSIONS_SWR_CACHE,
        cron._CRON_JOBS_SWR_CACHE,
        analytics._USAGE_ANALYTICS_SWR_CACHE,
        analytics._MODELS_ANALYTICS_SWR_CACHE,
        sessions._SESSION_STATS_SWR_CACHE,
    ):
        c.invalidate()


_ENDPOINT_CASES = [
    pytest.param(
        "/api/profiles/projects/tree",
        "hermes_cli.web_routers.profiles",
        "_PROJECTS_TREE_SWR_CACHE",
        "_compute_profiles_projects_tree",
        15.0,
        300.0,
        lambda v: {"projects": [{"id": f"p{v}"}], "active_id": None, "scoped_session_ids": [], "errors": []},
        lambda body: body["projects"][0]["id"],
        id="profiles_projects_tree",
    ),
    pytest.param(
        "/api/profiles/sessions",
        "hermes_cli.web_routers.profiles",
        "_PROFILES_SESSIONS_SWR_CACHE",
        "_compute_profiles_sessions",
        10.0,
        180.0,
        lambda v: {
            "sessions": [{"id": f"s{v}"}],
            "total": v,
            "profile_totals": {"default": v},
            "limit": 20,
            "offset": 0,
            "errors": [],
            "storage": {},
        },
        lambda body: body["sessions"][0]["id"],
        id="profiles_sessions",
    ),
    pytest.param(
        "/api/cron/jobs",
        "hermes_cli.web_routers.cron",
        "_CRON_JOBS_SWR_CACHE",
        "_list_cron_jobs_sync",
        10.0,
        180.0,
        lambda v: [{"id": f"job-{v}", "name": f"job-{v}"}],
        lambda body: body[0]["id"],
        id="cron_jobs",
    ),
    pytest.param(
        "/api/analytics/usage",
        "hermes_cli.web_routers.analytics",
        "_USAGE_ANALYTICS_SWR_CACHE",
        "_get_usage_analytics",
        30.0,
        600.0,
        lambda v: {
            "daily": [],
            "by_model": [],
            "by_task": [],
            "totals": {"total_sessions": v},
            "period_days": 30,
            "skills": [],
            "tools": [],
        },
        lambda body: body["totals"]["total_sessions"],
        id="analytics_usage",
    ),
    pytest.param(
        "/api/analytics/models",
        "hermes_cli.web_routers.analytics",
        "_MODELS_ANALYTICS_SWR_CACHE",
        "_get_models_analytics",
        30.0,
        600.0,
        lambda v: {"models": [{"model": f"m{v}"}], "totals": {"distinct_models": v}, "period_days": 30},
        lambda body: body["models"][0]["model"],
        id="analytics_models",
    ),
    pytest.param(
        "/api/sessions/stats",
        "hermes_cli.web_routers.sessions",
        "_SESSION_STATS_SWR_CACHE",
        "_compute_session_stats",
        30.0,
        600.0,
        lambda v: {"total": v, "active_store": v, "archived": 0, "messages": v * 10, "by_source": {"cli": v}},
        lambda body: body["total"],
        id="sessions_stats",
    ),
]


@pytest.mark.parametrize(
    "path,module_path,cache_attr,fetcher_attr,expected_fresh,expected_stale,payload_factory,marker_fn",
    _ENDPOINT_CASES,
)
def test_endpoint_swr_stale_response_under_100ms_and_refreshes_async(
    client,
    monkeypatch,
    path,
    module_path,
    cache_attr,
    fetcher_attr,
    expected_fresh,
    expected_stale,
    payload_factory,
    marker_fn,
):
    import importlib

    mod = importlib.import_module(module_path)
    cache: SWRCache = getattr(mod, cache_attr)
    assert cache.fresh_ttl_s == expected_fresh
    assert cache.stale_ttl_s == expected_stale

    clock = _FakeClock()
    monkeypatch.setattr(cache, "_clock", clock)
    cache.invalidate()

    calls = 0
    call_lock = threading.Lock()

    def slow_fetcher(*_args, **_kwargs):
        with call_lock:
            nonlocal calls
            calls += 1
            n = calls
        if n > 1:
            time.sleep(0.35)  # health: allow HX013 -- simulated slow backing fetcher to verify <100ms SWR response
        return payload_factory(n)

    monkeypatch.setattr(mod, fetcher_attr, slow_fetcher)

    # 1. Cold miss warms the cache with v1.
    r1 = client.get(path)
    assert r1.status_code == 200
    v1_marker = marker_fn(r1.json())
    assert calls == 1

    # 2. Fresh hit returns v1 instantly without calling fetcher again.
    clock.advance(expected_fresh / 2.0)
    t0 = time.monotonic()
    r_fresh = client.get(path)
    assert r_fresh.status_code == 200
    assert marker_fn(r_fresh.json()) == v1_marker
    assert (time.monotonic() - t0) * 1000.0 < 100.0
    assert calls == 1

    # 3. Stale hit returns v1 in <100ms even though fetcher sleeps 0.35s!
    clock.advance(expected_fresh + 1.0)
    t1 = time.monotonic()
    r_stale = client.get(path)
    stale_ms = (time.monotonic() - t1) * 1000.0
    assert r_stale.status_code == 200
    assert marker_fn(r_stale.json()) == v1_marker
    assert stale_ms < 100.0, f"stale hit on {path} took {stale_ms:.1f}ms (expected <100ms)"

    # 4. Wait for background refresh to complete, then verify v2 is served fast.
    expected_v2_marker = marker_fn(payload_factory(2))
    assert _wait_until(
        lambda: marker_fn(client.get(path).json()) == expected_v2_marker,
        timeout=2.0,
        interval=0.02,
    ), f"background refresh did not update {path} to v2"
    assert calls == 2

    t2 = time.monotonic()
    r_refreshed = client.get(path)
    assert r_refreshed.status_code == 200
    assert marker_fn(r_refreshed.json()) == expected_v2_marker
    assert (time.monotonic() - t2) * 1000.0 < 100.0
