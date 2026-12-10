"""Startup readiness must build real sidebar pages before native acceptance reads them."""

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import web_server as ws
from hermes_cli import web_server_app as lifecycle
from hermes_cli.subcommands.dashboard import build_serve_parser
from hermes_cli.web_routers import profiles, sessions


@pytest.fixture
def sidebar_app(monkeypatch):
    app = FastAPI(lifespan=lifecycle.app_lifespan)
    app.state.warm_sidebar = True
    monkeypatch.setattr(ws, "app", app)

    @contextlib.asynccontextmanager
    async def services(_app):
        yield

    monkeypatch.setattr(lifecycle, "standalone_lifespan", services)
    profiles._PROJECTS_TREE_SWR_CACHE.invalidate()
    sessions._SESSION_LIST_SWR_CACHE.invalidate()
    app.include_router(profiles.sessions_router)
    app.include_router(sessions.list_router)
    yield app
    profiles._PROJECTS_TREE_SWR_CACHE.invalidate()
    sessions._SESSION_LIST_SWR_CACHE.invalidate()


def test_readiness_waits_for_real_snapshots_then_cold_http_hits_memory(sidebar_app, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def tree(**kwargs):
        calls.append(("tree", kwargs))
        entered.set()
        assert release.wait(5)
        return {"projects": [{"id": "project"}], "scoped_session_ids": ["session"], "errors": []}

    def page(**kwargs):
        calls.append(("sessions", kwargs))
        return {"sessions": [{"id": "session", "started_at": time.time()}], "total": 1,
                "limit": kwargs["limit"], "offset": kwargs["offset"], "storage": {}}

    monkeypatch.setattr(profiles, "_compute_profiles_projects_tree", tree)
    monkeypatch.setattr(sessions, "_compute_sessions", page)

    def start_and_read():
        with TestClient(sidebar_app) as client:
            # These are the first HTTP calls in the cold process. A producer call
            # here means readiness did not publish the snapshots the canary uses.
            def forbidden(**_kwargs):
                raise AssertionError("cold HTTP request repeated the startup scan")
            monkeypatch.setattr(profiles, "_compute_profiles_projects_tree", forbidden)
            monkeypatch.setattr(sessions, "_compute_sessions", forbidden)
            started = time.monotonic()
            for path in ("/api/profiles/projects/tree",
                         "/api/profiles/projects/tree?preview_limit=2000"):
                result = client.get(path)
                assert result.status_code == 200
                assert result.json()["scoped_session_ids"] == ["session"]
            result = client.get("/api/sessions?limit=100")
            assert result.status_code == 200
            assert result.json()["sessions"][0]["id"] == "session"
            assert result.json()["total"] == 1
            assert time.monotonic() - started < 2.0

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(start_and_read)
        try:
            assert entered.wait(5)
            assert not future.done()  # readiness is waiting, not reporting a false success
        finally:
            release.set()
        future.result(timeout=10)
    assert [name for name, _ in calls] == ["tree", "tree", "sessions"]
    assert calls[0][1] == {"preview_limit": 3, "session_limit": 2000, "profile": None}
    assert calls[1][1] == {"preview_limit": 2000, "session_limit": 2000, "profile": None}
    assert calls[2][1]["limit"] == 100


@pytest.mark.parametrize("failure", ["tree", "full_tree", "sessions", "exception"])
def test_failed_warm_read_never_reports_ready(sidebar_app, monkeypatch, failure):
    def tree(**kwargs):
        if failure == "exception":
            raise RuntimeError("unavailable")
        failed = failure == "tree" or (failure == "full_tree" and kwargs["preview_limit"] == 2000)
        return {"projects": [], "errors": [{"profile": "default"}] if failed else []}
    monkeypatch.setattr(profiles, "_compute_profiles_projects_tree", tree)
    monkeypatch.setattr(sessions, "_compute_sessions", lambda **_kwargs: {
        "sessions": [], "storage": {"default": "corrupt"} if failure == "sessions" else {}})
    with pytest.raises(RuntimeError):
        with TestClient(sidebar_app):
            pytest.fail("readiness must not succeed")


def test_ordinary_startup_does_not_read_sidebar(sidebar_app, monkeypatch):
    sidebar_app.state.warm_sidebar = False
    def forbidden():
        pytest.fail("ordinary startup must remain lightweight")
    monkeypatch.setattr(lifecycle, "_warm_sidebar_snapshots", forbidden)
    with TestClient(sidebar_app):
        pass


def test_opt_in_parser():
    parser = build_serve_parser(cmd_dashboard=lambda _args: None)
    assert not parser.parse_args([]).warm_sidebar
    assert parser.parse_args(["--warm-sidebar"]).warm_sidebar


def test_snapshot_keys_isolate_filters_and_mutations(sidebar_app, monkeypatch):
    calls = []
    def page(**kwargs):
        calls.append(kwargs)
        return {"sessions": [], "total": len(calls), "storage": {}}
    monkeypatch.setattr(sessions, "_compute_sessions", page)
    params = dict(limit=100, offset=0, min_messages=0, archived="exclude", order="created",
                  source=None, sources=None, exclude_sources=None, cwd_prefix=None, full=False, profile=None)
    assert sessions.get_sessions(**params)["total"] == 1
    assert sessions.get_sessions(**params)["total"] == 1
    assert sessions.get_sessions(**(params | {"profile": "other"}))["total"] == 2
    assert sessions.get_sessions(**(params | {"offset": 1}))["total"] == 3
    assert sessions.get_sessions(**(params | {"full": True}))["total"] == 4
    sessions._invalidate_session_caches()
    assert sessions.get_sessions(**params)["total"] == 5
