"""SessionState v2 serve startup: config switch, no state.db creation, clean stop. [daveey]"""
from __future__ import annotations

import asyncio

import pytest

from hermes_cli import session_state_startup as startup
from hermes_session_state_store import current, install


def test_enabled_follows_config(monkeypatch):
    from hermes_cli import config

    for value, expected in ((True, True), (False, False), ("off", False), (None, True)):
        cfg = {} if value is None else {"session_state": {"enabled": value}}
        monkeypatch.setattr(config, "load_config_readonly", lambda cfg=cfg: cfg)
        assert startup.enabled() is expected


def test_start_without_a_state_db_creates_nothing(tmp_path):
    previous = install(None)
    try:
        assert startup.start(tmp_path) is None
        assert not (tmp_path / "state.db").exists() and current() is None
    finally:
        install(previous)


def test_start_and_stop_with_a_state_db(tmp_path, kanban_root, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_state import SessionDB

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    SessionDB(db_path=tmp_path / "state.db").close()
    previous = install(None)
    try:
        store = startup.start(tmp_path, tick_s=0.05)
        assert store is not None and current() is store
        other = tmp_path / "secondary"
        other.mkdir()
        token = set_hermes_home_override(str(other))
        try:
            assert current() is None  # a context bound to another profile home never sees this store
        finally:
            reset_hermes_home_override(token)
        assert current() is store
        startup.stop(store)
        assert current() is None
    finally:
        install(previous)


class _FakeStore:
    pass


def _gated_start(monkeypatch, *, fail: object = False):
    """Replace ``start``/``stop`` with a start that blocks until released; returns the controls."""
    import threading
    from types import SimpleNamespace

    control = SimpleNamespace(entered=threading.Event(), release=threading.Event(), store=_FakeStore(),
                              started=0, stopped=[], closing=threading.Event())

    def start():
        control.started += 1
        control.entered.set()
        assert control.release.wait(10)
        if fail:
            raise fail if isinstance(fail, BaseException) else RuntimeError("state.db unreadable")
        return control.store

    close = startup._Startup.close

    def observed_close(self):
        control.closing.set()  # shutdown has reached the join: it cannot pass it before ``release``
        close(self)

    monkeypatch.setattr(startup, "enabled", lambda: True)
    monkeypatch.setattr(startup, "start", start)
    monkeypatch.setattr(startup, "stop", control.stopped.append)
    monkeypatch.setattr(startup._Startup, "close", observed_close)
    return control


async def _reached(event) -> None:
    assert await asyncio.to_thread(event.wait, 5)
    for _ in range(3):  # let anything already scheduled on the loop land
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_lifespan_serves_before_the_store_has_started(monkeypatch):
    control = _gated_start(monkeypatch)
    async with startup.lifespan(None):
        # The server is up (the body runs) while start is still inside its slow baseline.
        assert await asyncio.to_thread(control.entered.wait, 5)
        assert not control.release.is_set() and control.stopped == []
        control.release.set()
    assert control.started == 1 and control.stopped == [control.store]


@pytest.mark.asyncio
async def test_shutdown_during_start_waits_and_stops_the_late_store(monkeypatch):
    control = _gated_start(monkeypatch)
    manager = startup.lifespan(None)
    await manager.__aenter__()
    assert await asyncio.to_thread(control.entered.wait, 5)
    leaving = asyncio.ensure_future(manager.__aexit__(None, None, None))
    await _reached(control.closing)
    assert not leaving.done() and control.stopped == []  # never abandons a start that will install a store
    control.release.set()
    await asyncio.wait_for(leaving, 5)
    assert control.stopped == [control.store]


@pytest.mark.asyncio
async def test_cancelled_shutdown_still_stops_the_store(monkeypatch):
    control = _gated_start(monkeypatch)

    async def serve():
        async with startup.lifespan(None):
            await asyncio.Event().wait()

    task = asyncio.ensure_future(serve())
    assert await asyncio.to_thread(control.entered.wait, 5)
    task.cancel()  # leaves the body
    await _reached(control.closing)
    task.cancel()  # lands on the shutdown wait itself
    await _reached(control.closing)
    assert not task.done() and control.stopped == []
    control.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert control.stopped == [control.store]


@pytest.mark.asyncio
async def test_cancellation_arriving_only_during_shutdown_is_not_swallowed(monkeypatch):
    control = _gated_start(monkeypatch)
    manager = startup.lifespan(None)
    await manager.__aenter__()
    assert await asyncio.to_thread(control.entered.wait, 5)
    leaving = asyncio.ensure_future(manager.__aexit__(None, None, None))  # the body left normally
    await _reached(control.closing)
    for _ in range(2):  # each one lands on the shutdown wait; neither may end it
        leaving.cancel()
        await _reached(control.closing)
        assert not leaving.done() and control.stopped == []
    control.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(leaving, 5)
    assert control.stopped == [control.store]


@pytest.mark.asyncio
async def test_failed_start_is_logged_and_stops_nothing(monkeypatch, caplog):
    control = _gated_start(monkeypatch, fail=True)
    control.release.set()
    with caplog.at_level("WARNING", logger=startup.__name__):
        async with startup.lifespan(None):
            pass
    assert control.started == 1 and control.stopped == []
    assert "session state store unavailable" in caplog.text


@pytest.mark.asyncio
async def test_config_backend_loss_during_start_is_logged_not_dropped(monkeypatch, caplog):
    """``ConfigBackendUnavailable`` is a SystemExit: a thread that lets it out ends silently (no log, no hook)."""
    import threading

    from hermes_cli.config_backend import ConfigBackendUnavailable

    hooked = []
    monkeypatch.setattr(threading, "excepthook", lambda args: hooked.append(args.exc_type))
    control = _gated_start(monkeypatch, fail=ConfigBackendUnavailable("backend down"))
    control.release.set()
    with caplog.at_level("WARNING", logger=startup.__name__):
        async with startup.lifespan(None):
            pass
    assert control.started == 1 and control.stopped == [] and hooked == []
    assert "session state store unavailable" in caplog.text and "ConfigBackendUnavailable" in caplog.text


@pytest.mark.asyncio
async def test_stop_failure_after_a_cancelled_shutdown_is_not_lost(monkeypatch):
    control = _gated_start(monkeypatch)

    def failing_stop(store):
        control.stopped.append(store)
        raise TimeoutError("session-state worker did not stop; sources retained")

    monkeypatch.setattr(startup, "stop", failing_stop)
    manager = startup.lifespan(None)
    await manager.__aenter__()
    assert await asyncio.to_thread(control.entered.wait, 5)
    leaving = asyncio.ensure_future(manager.__aexit__(None, None, None))
    await _reached(control.closing)
    (closing,) = [task for task in asyncio.all_tasks() if getattr(task.get_coro(), "__name__", "") == "to_thread"]
    # The cancellation lands as the stop fails: shutdown wakes cancelled with the close already done, so only
    # reading its result brings the stop error out.
    closing.add_done_callback(lambda _: leaving.cancel())
    control.release.set()
    with pytest.raises(TimeoutError, match="did not stop"):
        await asyncio.wait_for(leaving, 5)
    assert control.stopped == [control.store]


@pytest.mark.asyncio
async def test_disabled_lifespan_never_starts(monkeypatch):
    control = _gated_start(monkeypatch)
    monkeypatch.setattr(startup, "enabled", lambda: False)
    async with startup.lifespan(None):
        pass
    assert control.started == 0 and control.stopped == []


@pytest.mark.asyncio
async def test_start_keeps_the_callers_profile_home(tmp_path, monkeypatch):
    """The start thread is context-bound: ``install`` keys the store by the home bound where the server started."""
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    seen = []
    monkeypatch.setattr(startup, "enabled", lambda: True)
    monkeypatch.setattr(startup, "start", lambda: seen.append(get_hermes_home()))
    token = set_hermes_home_override(str(tmp_path))
    try:
        async with startup.lifespan(None):
            pass
    finally:
        reset_hermes_home_override(token)
    assert seen == [tmp_path]
