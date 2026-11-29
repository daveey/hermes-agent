"""Plugin profile-scope ingress waits for the YAML bridge transaction without stalling the event loop.

A plugin request's scope preparation (``_config_profile_scope`` -> ``launch_secret_scope`` ->
``follow_bridged_env``) takes ``YAML_ENV_LOCK`` so a config load's bridge publishes all-or-nothing.
That wait used to run ON the event loop (middleware ``plugin_request_scope`` and the route
dependency ``_plugin_route_secret_scope``): while a load held the lock, health and every other request
queued behind it (a 13 s loop stall, a board request past its 20 s deadline).

Driven through the real ASGI app (httpx ``ASGITransport`` on this test's own loop, not a threaded
``TestClient``) with a REAL bridge transaction held by a fixture thread
(``yaml_env_transaction`` + ``yaml_env_refresh`` + ``yaml_env_setter``). The atomic publication, the
revocation, ``.env``/external-source precedence, the rollback and secondary-profile isolation stay
as they were; only WHERE the wait happens moved. Fixture values are synthetic.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest

from agent.secret_scope import current_secret_scope
from gateway.bridged_env import BRIDGED_ENV_MARKER_PREFIX, YAML_ENV_LOCK, bridged_env_digest
from hermes_cli import plugins as plugins_mod
from hermes_cli import web_server
from hermes_cli.web_server_profiles import _config_profile_scope, config_profile_scope_async
from hermes_constants import get_hermes_home, get_hermes_home_override
from tests.hermes_cli import test_plugin_api_consent_gate as consent_gate

daemon = consent_gate.daemon  # the multiplexed daemon stand-in fixture
_plugins = consent_gate._plugins

NAME = "scope-ingress-probe"
PROBE = f"/api/plugins/{NAME}/probe"
SYNC_PROBE = f"/api/plugins/{NAME}/sync-probe"
LISTED, REVOKED, DOTENV, EXTERNAL, OPERATOR = (
    "TELEGRAM_ALLOWED_USERS", "DISCORD_ALLOWED_USERS", "PLG_INGRESS_DOTENV", "PLG_INGRESS_EXTERNAL",
    "PLG_INGRESS_OPERATOR")
NAMES = (LISTED, REVOKED, DOTENV, EXTERNAL, OPERATOR)

_PROBE_API = '''
from pathlib import Path

from fastapi import APIRouter

router = APIRouter()
NAMES = __NAMES__


def _snapshot():
    from agent.secret_scope import current_secret_scope
    from hermes_constants import get_hermes_home
    scope = current_secret_scope()
    with Path(__file__).with_name("ENTERED").open("a") as entered:
        entered.write("x")
    return {"home": str(get_hermes_home()), "values": {n: (scope or {}).get(n) for n in NAMES}}


@router.get("/probe")
async def probe():
    return _snapshot()


@router.get("/sync-probe")
def sync_probe():
    return _snapshot()
'''.replace("__NAMES__", repr(NAMES))


@pytest.fixture(autouse=True)
def _bundled_root(tmp_path, monkeypatch):
    root = tmp_path / "bundled"
    root.mkdir()
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: root)


def _bridge(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    monkeypatch.setenv(BRIDGED_ENV_MARKER_PREFIX + name, bridged_env_digest(value))


@pytest.fixture
def probe(daemon, monkeypatch):
    """The probe plugin mounted for the launch profile and ``beta``, with a bridged launch env."""
    from hermes_cli import env_loader

    dashboard = plugins_mod.get_bundled_plugins_dir() / NAME / "dashboard"
    dashboard.mkdir(parents=True)
    (dashboard / "manifest.json").write_text(json.dumps({"name": NAME, "api": "plugin_api.py"}))
    (dashboard / "plugin_api.py").write_text(_PROBE_API)
    (dashboard / "index.js").write_text("export {}\n")
    (daemon.launch / ".env").write_text(f"{DOTENV}=launch-dotenv\n{EXTERNAL}=launch-dotenv-loses\n")
    (daemon.beta / ".env").write_text(f"{DOTENV}=beta-dotenv\n")
    _plugins(daemon.launch)
    _plugins(daemon.beta)
    # an external source (vault, 1Password...) wins over the profile's own .env
    monkeypatch.setitem(env_loader._SECRET_SOURCE_VALUES_BY_HOME, env_loader._home_key(daemon.launch),
                        {EXTERNAL: "launch-external"})
    _bridge(monkeypatch, LISTED, "111")
    _bridge(monkeypatch, REVOKED, "999")
    monkeypatch.setenv(OPERATOR, "operator-env")  # no marker: the operator's, never the bridge's
    monkeypatch.setenv(DOTENV, "ambient-env-loses-to-dotenv")
    daemon.entered = dashboard / "ENTERED"
    daemon.asgi = daemon.client.app
    return daemon


class _Bridge:
    """A fixture worker running a real bridge load, held open between its writes and its commit."""

    def __init__(self, *, fail: bool = False):
        self.held, self.release, self.fail = threading.Event(), threading.Event(), fail
        self.thread = threading.Thread(target=self._load, daemon=True)

    def _load(self):
        from gateway.platforms._shared import yaml_env_refresh, yaml_env_setter, yaml_env_transaction
        try:
            with yaml_env_transaction(), yaml_env_refresh():
                yaml_env_setter()(LISTED, "222")  # REVOKED is not re-bridged: retracted at commit
                self.held.set()
                self.release.wait(30)
                if self.fail:
                    raise RuntimeError("typed config construction failed")
        except RuntimeError:
            pass
        finally:
            self.held.set()

    def __enter__(self):
        self.thread.start()
        assert self.held.wait(10)
        # mid-load: the new list is already in the env, the retraction has not run
        import os
        if not self.fail:
            assert os.environ[LISTED] == "222" and os.environ[REVOKED] == "999"
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(10)


async def _ticks(stop: asyncio.Event, gaps: list[float]):
    last = time.perf_counter()
    while not stop.is_set():
        await asyncio.sleep(0.005)
        now = time.perf_counter()
        gaps.append(now - last)
        last = now


async def _contended(daemon, path, *, fail=False, headers=None, release_after=3.0):
    """Hold a bridge load, send one plugin request into it, and report what the loop did meanwhile."""
    headers = headers or daemon.owner
    transport = httpx.ASGITransport(app=daemon.asgi)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=30) as client:
        warm = await client.get(PROBE, headers=daemon.owner)  # mounts the plugin, freezes the launch env
        assert warm.status_code == 200, warm.text
        assert warm.json()["values"][LISTED] == "111"
        daemon.entered.unlink()
        gaps: list[float] = []
        stop = asyncio.Event()
        ticker = asyncio.create_task(_ticks(stop, gaps))
        with _Bridge(fail=fail) as load:
            # a hung implementation (loop blocked on the lock) is released by this timer, not forever
            watchdog = threading.Timer(release_after, load.release.set)
            watchdog.start()
            request = asyncio.create_task(client.get(path, headers=headers))
            await asyncio.sleep(0.4)  # health: allow HX013 -- the window in which the request must still be waiting IS the behaviour under test
            report = {"request_done_while_held": request.done(),
                      "entered_while_held": daemon.entered.exists(),
                      "release_set_by_watchdog": load.release.is_set()}
            started = time.perf_counter()
            health = await asyncio.wait_for(client.get("/api/health"), 5)
            report["health_status"], report["health_seconds"] = health.status_code, time.perf_counter() - started
            report["max_loop_gap"] = max(gaps, default=0.0)
            watchdog.cancel()
        response = await asyncio.wait_for(request, 10)
        stop.set()
        await ticker
        report["response"] = response
        report["entered_after"] = daemon.entered.exists()
        return report


def _assert_loop_stayed_free(report):
    assert not report["release_set_by_watchdog"], "the loop was blocked until the watchdog released the lock"
    assert report["max_loop_gap"] < 0.25, report
    assert report["health_status"] == 200 and report["health_seconds"] < 1.0, report
    assert not report["request_done_while_held"]  # the request WAITS for the bridge...
    assert not report["entered_while_held"]  # ...and the plugin handler has not run


def _complete_publication(values):
    assert values[LISTED] == "222"  # the load's new list
    assert values[REVOKED] is None  # the retraction published with it (immediate revocation)
    assert values[DOTENV] == "launch-dotenv"  # the profile's .env beats the ambient env
    assert values[EXTERNAL] == "launch-external"  # an external source beats .env
    assert values[OPERATOR] == "operator-env"  # an operator value is never replaced by the bridge


@pytest.mark.parametrize("path", [PROBE, SYNC_PROBE], ids=["async-handler", "sync-handler"])
def test_dependency_ingress_waits_off_the_loop_and_sees_the_complete_publication(probe, path):
    report = asyncio.run(_contended(probe, path))

    _assert_loop_stayed_free(report)
    response = report["response"]
    assert response.status_code == 200, response.text
    assert report["entered_after"]
    _complete_publication(response.json()["values"])
    assert response.json()["home"] == str(probe.launch)


def test_middleware_ingress_waits_off_the_loop_too(probe):
    """``?profile=<launch profile's own name>`` makes the HTTP middleware scope the request itself
    (before routing), then the route dependency scopes it again: both waits are off the loop."""
    report = asyncio.run(_contended(probe, PROBE + "?profile=default"))

    _assert_loop_stayed_free(report)
    assert report["response"].status_code == 200, report["response"].text
    _complete_publication(report["response"].json()["values"])


def test_a_failed_load_publishes_nothing_and_the_request_sees_the_last_good_state(probe):
    report = asyncio.run(_contended(probe, PROBE, fail=True))

    _assert_loop_stayed_free(report)
    values = report["response"].json()["values"]
    assert values[LISTED] == "111" and values[REVOKED] == "999"  # rolled back, never half-applied
    assert values[DOTENV] == "launch-dotenv"


def test_a_secondary_profile_is_isolated_and_not_held_by_the_launch_bridge(probe):
    """The secondary's scope is its own files only: it does not wait for the launch bridge's lock
    and never sees the launch profile's bridged lists."""
    async def run():
        transport = httpx.ASGITransport(app=probe.asgi)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=30) as client:
            assert (await client.get(PROBE, headers=probe.owner)).status_code == 200
            with _Bridge() as load:
                response = await asyncio.wait_for(client.get(PROBE + "?profile=beta", headers=probe.owner), 2)
                assert not load.release.is_set()
            return response

    response = asyncio.run(run())

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["home"] == str(probe.beta)
    assert body["values"][DOTENV] == "beta-dotenv"
    assert body["values"][LISTED] is None and body["values"][REVOKED] is None
    assert body["values"][EXTERNAL] is None and body["values"][OPERATOR] is None


# --- the scope helper itself: same-task install/reset, errors, cancellation, nesting, sync parity ---------


def _state():
    scope = current_secret_scope()
    return get_hermes_home_override(), (None if scope is None else id(scope))


def test_tokens_install_and_reset_in_the_request_task_on_success_and_error(probe, monkeypatch):
    from agent import secret_scope

    tasks = {"set": [], "reset": []}
    real_set, real_reset = secret_scope.set_secret_scope, secret_scope.reset_secret_scope

    def set_scope(*a, **kw):
        tasks["set"].append((asyncio.current_task(), threading.get_ident()))
        return real_set(*a, **kw)

    def reset_scope(token):
        tasks["reset"].append((asyncio.current_task(), threading.get_ident()))
        return real_reset(token)

    monkeypatch.setattr(secret_scope, "set_secret_scope", set_scope)
    monkeypatch.setattr(secret_scope, "reset_secret_scope", reset_scope)

    async def run():
        me, loop_thread = asyncio.current_task(), threading.get_ident()
        before = _state()
        async with config_profile_scope_async("beta") as scoped:
            assert scoped == probe.beta and get_hermes_home() == probe.beta
        assert _state() == before
        with pytest.raises(ValueError):
            async with config_profile_scope_async(None):
                assert current_secret_scope() is not None
                raise ValueError("handler failed")
        assert _state() == before
        assert tasks["set"] == tasks["reset"] == [(me, loop_thread)] * 2

    asyncio.run(run())


def test_cancelling_while_waiting_installs_nothing_and_cancelling_inside_restores(probe):
    async def run():
        before = _state()
        outcomes = []

        async def waiting():
            try:
                async with config_profile_scope_async(None):
                    outcomes.append("entered")
            finally:
                outcomes.append(_state())

        with _Bridge() as load:
            task = asyncio.create_task(waiting())
            await asyncio.sleep(0.3)  # health: allow HX013 -- the window in which the request must still be waiting IS the behaviour under test
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            load.release.set()
        assert outcomes == [before]  # never entered, nothing left installed

        inside = asyncio.Event()

        async def holding():
            try:
                async with config_profile_scope_async("beta"):
                    inside.set()
                    await asyncio.Event().wait()  # hangs until the cancellation under test
            finally:
                outcomes.append(_state())

        task = asyncio.create_task(holding())
        await asyncio.wait_for(inside.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert outcomes[-1] == before
        assert _state() == before

    asyncio.run(run())


def test_nested_explicit_current_and_native_scopes_keep_their_semantics(probe):
    from hermes_cli.web_server_profiles import _hermes_home_scope

    async def run():
        async with config_profile_scope_async("beta"):
            for nested in (None, "", "current", "beta"):  # current = the request's EFFECTIVE home
                async with config_profile_scope_async(nested) as scoped:
                    assert get_hermes_home() == probe.beta and scoped == probe.beta
                    assert current_secret_scope().get(DOTENV) == "beta-dotenv"
            async with config_profile_scope_async("default") as scoped:  # explicit: the launch profile
                assert scoped is None and get_hermes_home() == probe.launch
                assert current_secret_scope().get(DOTENV) == "launch-dotenv"
            assert get_hermes_home() == probe.beta  # unwound to the enclosing scope
        # a native ticket's override (task-local home) is the effective home of "current"
        with _hermes_home_scope(probe.beta):
            async with config_profile_scope_async(None) as scoped:
                assert scoped == probe.beta and current_secret_scope().get(DOTENV) == "beta-dotenv"

    asyncio.run(run())


def test_the_sync_scope_still_serves_sync_callers_with_the_same_result(probe):
    async def run():
        async with config_profile_scope_async(None):
            via_async = dict(current_secret_scope())
        async with config_profile_scope_async("beta"):
            via_async_beta = dict(current_secret_scope())
        return via_async, via_async_beta

    via_async, via_async_beta = asyncio.run(run())
    with _config_profile_scope(None) as scoped:
        assert scoped is None and dict(current_secret_scope()) == via_async
    with _config_profile_scope("beta") as scoped:
        assert scoped == probe.beta and dict(current_secret_scope()) == via_async_beta
    with YAML_ENV_LOCK:  # the sync path still waits for (and re-enters) the lock on its own thread
        with _config_profile_scope(None):
            pass
