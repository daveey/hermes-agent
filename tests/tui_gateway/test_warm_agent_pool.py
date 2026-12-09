"""Unit tests for the 1-slot warm AIAgent pool and immediate prompt phase updates."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tui_gateway import warm_agent_pool as pool


@pytest.fixture(autouse=True)
def _clean_pool():
    pool.reset_warm_agent_pool()
    yield
    pool.reset_warm_agent_pool()


def _fake_server(
    *,
    model_target=("claude-sonnet-4-6", "anthropic"),
    cfg=None,
    cbs=None,
    make_agent_fn=None,
):
    cbs = cbs or {"status_callback": MagicMock(name="new_status_cb"), "stream_delta_callback": MagicMock(name="new_stream_cb")}
    return SimpleNamespace(
        _config_model_target=lambda: model_target,
        _load_cfg=lambda: cfg if cfg is not None else {},
        is_truthy_value=lambda v: str(v or "").strip().lower() in {"1", "true", "yes", "on"},
        _parse_tui_skills_env=list,
        _session_source=lambda s: s.get("source", "gui"),
        _session_auth_user_id=lambda s: s.get("auth_user_id"),
        _session_cwd=lambda s: s.get("cwd", "/tmp/project"),
        _context_cwd_is_launch_artifact=lambda s: not bool(s.get("explicit_cwd")),
        _agent_cbs=lambda sid: {k: (lambda *_a, _sid=sid, _fn=v: _fn(_sid, *_a)) for k, v in cbs.items()},
        _bind_build_profile_scopes=lambda _ph: None,
        _release_build_profile_scopes=lambda _sc: None,
        _new_session_key=lambda: "20261209_070000_aaaaaa",
        _make_agent=make_agent_fn or MagicMock(),
    )


def _fake_agent(session_id="20261209_065900_000000"):
    mem_mgr = MagicMock()
    cc = MagicMock()
    cc.context_length = 200_000
    agent = SimpleNamespace(
        session_id=session_id,
        session_start=None,
        session_cwd=None,
        _context_cwd_is_launch_artifact=True,
        _subdirectory_hints=None,
        _cached_system_prompt="stale-prompt",
        _session_db_created=True,
        _parent_session_id="old-parent",
        _todo_store=None,
        skip_context_files=False,
        platform="gui",
        model="claude-sonnet-4-6",
        _session_db=None,
        persistence=None,
        _gateway_session_key=None,
        _memory_manager=mem_mgr,
        context_compressor=cc,
        status_callback=MagicMock(name="old_status_cb"),
        stream_delta_callback=MagicMock(name="old_stream_cb"),
        close=MagicMock(),
    )
    return agent


def test_is_session_warm_eligible_gates_non_standard_sessions(monkeypatch):
    srv = _fake_server()
    base = {"source": "gui", "cwd": "/tmp/work"}
    assert pool.is_session_warm_eligible(srv, base) is True

    for override in (
        {"profile_home": "/tmp/other-profile"},
        {"resume_session_id": "20261209_000000_111111"},
        {"resume_runtime_overrides": {"model": "x"}},
        {"model_override": {"model": "gpt-5"}},
        {"create_reasoning_override": {"effort": "high"}},
        {"create_service_tier_override": "flex"},
        {"parent_session_id": "parent-1"},
        {"seeded": True},
        {"history": [{"role": "user", "content": "hi"}]},
    ):
        assert pool.is_session_warm_eligible(srv, {**base, **override}) is False

    disabled_srv = _fake_server(cfg={"tui_gateway": {"warm_agent_pool": False}})
    assert pool.is_session_warm_eligible(disabled_srv, base) is False


def test_pop_warm_agent_rebinds_all_session_specific_fields():
    status_mock = MagicMock()
    srv = _fake_server(cbs={"status_callback": status_mock})
    agent = _fake_agent()
    fp = pool.compute_warm_fingerprint(srv, platform="gui", user_id="u-1")
    assert fp is not None

    with pool._pool_lock:
        pool._slot = pool._WarmSlot(agent=agent, fingerprint=fp, created_at=time.monotonic())

    session = {"source": "gui", "auth_user_id": "u-1", "cwd": "/Users/daveey/code/demo", "explicit_cwd": True}
    popped = pool.pop_warm_agent(srv, "ui-sid-42", "20261209_070100_abcdef", session)

    assert popped is agent
    assert agent.session_id == "20261209_070100_abcdef"
    assert agent.session_cwd == "/Users/daveey/code/demo"
    assert agent._context_cwd_is_launch_artifact is False
    assert agent._cached_system_prompt is None
    assert agent._session_db_created is False
    assert agent._parent_session_id is None
    assert agent._memory_manager.on_session_switch.called
    agent._memory_manager.on_session_switch.assert_called_once_with(
        "20261209_070100_abcdef", parent_session_id="", reset=True
    )
    assert agent.context_compressor.bind_session_state.called
    assert agent.context_compressor.on_session_start.called
    # Rebound callback targets the real UI sid
    agent.status_callback("phase", "Thinking…")
    status_mock.assert_called_once_with("ui-sid-42", "phase", "Thinking…")
    # Slot is now empty
    assert pool.pop_warm_agent(srv, "ui-sid-43", "20261209_070101_123456", session) is None


def test_pop_warm_agent_evicts_and_closes_on_fingerprint_or_ttl_mismatch():
    srv_a = _fake_server(model_target=("claude-sonnet-4-6", "anthropic"))
    srv_b = _fake_server(model_target=("gpt-5", "openai"))
    agent_a = _fake_agent()
    fp_a = pool.compute_warm_fingerprint(srv_a, platform="gui", user_id=None)

    # Model mismatch -> evicted and closed
    with pool._pool_lock:
        pool._slot = pool._WarmSlot(agent=agent_a, fingerprint=fp_a, created_at=time.monotonic())
    assert pool.pop_warm_agent(srv_b, "sid-1", "key-1", {"source": "gui"}) is None
    agent_a.close.assert_called_once()

    # TTL expired -> evicted and closed
    agent_b = _fake_agent()
    with pool._pool_lock:
        pool._slot = pool._WarmSlot(agent=agent_b, fingerprint=fp_a, created_at=time.monotonic() - 9999.0)
    assert pool.pop_warm_agent(srv_a, "sid-2", "key-2", {"source": "gui"}) is None
    agent_b.close.assert_called_once()


def test_schedule_warm_replenish_and_shutdown():
    built = _fake_agent()
    built_event = threading.Event()

    def _make(*_args, **_kwargs):
        built_event.set()
        return built

    srv = _fake_server(make_agent_fn=_make)
    pool.schedule_warm_replenish(srv, platform="gui", user_id=None, delay=0.0)
    assert built_event.wait(timeout=5.0)
    # Wait briefly for parking after _make_agent returns
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with pool._pool_lock:
            if pool._slot is not None:
                break
        time.sleep(0.01)

    with pool._pool_lock:
        assert pool._slot is not None
        assert pool._slot.agent is built

    pool.shutdown_warm_agent_pool()
    built.close.assert_called_once()
    with pool._pool_lock:
        assert pool._slot is None
        assert pool._shutting_down is True

    # Replenish after shutdown is a no-op
    srv2 = _fake_server(make_agent_fn=MagicMock())
    pool.schedule_warm_replenish(srv2, platform="gui", user_id=None, delay=0.0)
    srv2._make_agent.assert_not_called()


def test_prompt_submit_emits_phase_status_updates_for_interactive_turns(monkeypatch):
    from tui_gateway import server

    emitted: list[tuple[str, str, object]] = []
    monkeypatch.setattr(server, "_emit", lambda ev, sid, payload=None: emitted.append((ev, sid, payload)))

    # 1. Cold build pending -> _run_after_agent_ready emits "Preparing…" before waiting
    ready = threading.Event()
    session = {
        "agent_ready": ready,
        "history_lock": threading.Lock(),
        "running": True,
        "agent": None,
        "session_key": "20261209_070200_111111",
    }

    def _fake_wait(sess, rid, sid):
        ready.set()

    ran = []
    monkeypatch.setattr(server, "_wait_agent_for_prompt", _fake_wait)
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *a, **kw: ran.append((a, kw)))

    server._run_after_agent_ready("r1", "sid-phase", session, "hello", None, None, None)
    assert ("status.update", "sid-phase", {"kind": "phase", "text": "Preparing…"}) in emitted
    assert len(ran) == 1

    # 2. Hidden or diagnostic turns must NOT emit phase status.update
    emitted.clear()
    ready.clear()
    server._run_after_agent_ready("r2", "sid-phase", session, "diag", "hidden", None, None)
    server._run_after_agent_ready(
        "r3", "sid-phase", session, "diag", None, {"notification_category": "diagnostic"}, None
    )
    assert [e for e in emitted if e[0] == "status.update"] == []

