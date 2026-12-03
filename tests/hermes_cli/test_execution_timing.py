"""Tests for end-to-end Hermes gateway execution timing instrumentation."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
import pytest

from gateway.control_diagnostics import ControlDiagnostics
from hermes_cli import execution_timing as et
from hermes_cli import http_body_accounting as hba
from hermes_cli import loop_accounting as la
from hermes_cli import web_read_stages as wrs
from hermes_cli import web_thread_lanes as lanes


@pytest.fixture(autouse=True)
def _fresh():
    la.reset()
    yield
    la.reset()


def test_normalize_http_route_never_leaks_ids_or_queries():
    assert et.normalize_http_route("GET", "/api/sessions/sess_secret_123/messages") == (
        "GET /api/sessions/{session_id}/messages"
    )
    assert et.normalize_http_route("GET", "/api/plugins/core-update/version/") == (
        "GET /api/plugins/core-update/version"
    )
    assert et.normalize_http_route("GET", "/api/session-state/lin_abc") == (
        "GET /api/session-state/{session_id}"
    )
    assert et.normalize_http_route("POST", "/v1/chat/completions") == (
        "POST /v1/chat/completions"
    )
    assert et.normalize_http_route("GET", "/api/unknown/secret_path") == et.OTHER
    assert et.normalize_http_route("GET", "/api/sessions?token=secret") == et.OTHER


def test_sanitize_key_bounds_and_rejects_unsafe_values():
    assert et.sanitize_key("tool:kanban_show") == "tool:kanban_show"
    assert et.sanitize_key("prompt.submit") == "prompt.submit"
    assert et.sanitize_key("has spaces") == et.OTHER
    assert et.sanitize_key("has?query=1") == et.OTHER
    assert et.sanitize_key("a" * 97) == et.OTHER
    assert et.sanitize_key("") == et.OTHER


def test_quantiles_and_cardinality_cap():
    assert et.estimate_quantiles_ms([0] * (len(et.LATENCY_BOUNDS_MS) + 1), 0) == {
        "p50_ms": None,
        "p90_ms": None,
        "p99_ms": None,
    }
    # Record 100 samples: 90 at 8ms (bucket <=10ms), 9 at 400ms (bucket <=500ms), 1 at 3000ms (bucket <=5000ms)
    for _ in range(90):
        et.record("rpc", "session.list", wall_ns=8_000_000)
    for _ in range(9):
        et.record("rpc", "session.list", wall_ns=400_000_000)
    et.record("rpc", "session.list", wall_ns=3_000_000_000, queue_ns=50_000_000, error=True)

    snap = et.snapshot()
    row = snap["categories"]["rpc"]["keys"]["session.list"]
    assert row["count"] == 100
    assert row["errors"] == 1
    assert row["p50_ms"] == 10.0
    assert row["p90_ms"] == 10.0
    assert row["p99_ms"] == 500.0
    assert row["wall_ms_max"] == 3000.0
    assert row["queue_ms_max"] == 50.0

    # Cardinality cap sends excess distinct keys to "other"
    for i in range(et.MAX_KEYS_PER_CATEGORY + 10):
        et.record("turn_stages", f"tool:t_{i}", wall_ns=1_000_000)
    keys = et.snapshot()["categories"]["turn_stages"]["keys"]
    named = [k for k in keys if k != et.OTHER]
    assert len(named) == et.MAX_KEYS_PER_CATEGORY
    assert keys[et.OTHER]["count"] == 10


def test_stage_context_manager_records_success_and_error_without_masking():
    with et.stage("turn_stages", "prepare_input"):
        pass

    with pytest.raises(RuntimeError, match="boom"):
        with et.stage("turn_stages", "llm_api_call"):
            raise RuntimeError("boom")

    snap = la.snapshot()["execution_timings"]
    stages = snap["categories"]["turn_stages"]["keys"]
    assert stages["prepare_input"]["count"] == 1
    assert stages["prepare_input"]["errors"] == 0
    assert stages["llm_api_call"]["count"] == 1
    assert stages["llm_api_call"]["errors"] == 1


def test_slow_span_ring_buffer_respects_threshold_and_cap():
    et.set_slow_threshold_ms(10.0)
    et.record("control", "status", wall_ns=2_000_000)
    et.record("control", "identify", wall_ns=25_000_000, queue_ns=5_000_000)
    slow = et.snapshot()["slow_spans"]
    assert len(slow) == 1
    assert slow[0]["category"] == "control"
    assert slow[0]["key"] == "identify"
    assert slow[0]["wall_ms"] == 25.0
    assert slow[0]["queue_ms"] == 5.0

    for i in range(et.MAX_SLOW_SAMPLES + 25):
        et.record("control", "identify", wall_ns=15_000_000)
    assert len(et.snapshot()["slow_spans"]) == et.MAX_SLOW_SAMPLES


def test_http_body_accounting_records_http_execution_timings():
    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"hello", "more_body": False})

    async def err_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": b"busy", "more_body": False})

    async def run():
        app_ok = hba.wrap_http_body_accounting(ok_app)
        app_err = hba.wrap_http_body_accounting(err_app)
        scope_ok = {"type": "http", "method": "GET", "path": "/api/plugins/core-update/version"}
        scope_err = {"type": "http", "method": "GET", "path": "/api/session-state/abc123"}

        async def recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_msg):
            pass

        await app_ok(scope_ok, recv, send)
        await app_err(scope_err, recv, send)

    asyncio.run(run())
    hba_snap = hba.snapshot()
    assert hba_snap["routes"]["GET /api/plugins/core-update/version"]["response_finished"] == 1
    http_keys = et.snapshot()["categories"]["http"]["keys"]
    assert http_keys["GET /api/plugins/core-update/version"]["count"] == 1
    assert http_keys["GET /api/plugins/core-update/version"]["errors"] == 0
    assert http_keys["GET /api/plugins/core-update/version"]["ttfb_ms_max"] > 0
    assert http_keys["GET /api/session-state/{session_id}"]["count"] == 1
    assert http_keys["GET /api/session-state/{session_id}"]["errors"] == 1


def test_aiohttp_timing_middleware_strips_profile_prefix():
    mw = et.make_aiohttp_timing_middleware()

    class FakeReq:
        def __init__(self, method: str, path: str):
            self.method = method
            self.path = path

    async def ok_handler(_req):
        return web.Response(status=200, text="ok")

    async def fail_handler(_req):
        raise web.HTTPInternalServerError(text="err")

    async def run():
        await mw(FakeReq("POST", "/v1/chat/completions"), ok_handler)
        await mw(FakeReq("GET", "/p/secret-profile/v1/models"), ok_handler)
        with pytest.raises(web.HTTPInternalServerError):
            await mw(FakeReq("POST", "/v1/sessions/sess_1/chat"), fail_handler)

    asyncio.run(run())
    api_keys = et.snapshot()["categories"]["api_server"]["keys"]
    assert api_keys["POST /v1/chat/completions"]["count"] == 1
    assert api_keys["GET /v1/models"]["count"] == 1
    assert api_keys["POST /v1/sessions/{session_id}/chat"]["errors"] == 1
    assert all("secret-profile" not in k for k in api_keys)


def test_control_diagnostics_records_fast_requests_too():
    class _DoneFuture:
        def cancelled(self):
            return False

    diag = ControlDiagnostics()
    timing = diag.accepted()
    timing.verb = "identify"
    timing.enqueue()
    timing.run(lambda: "ok")
    timing.work_done(_DoneFuture())
    timing.finish()

    ctrl = et.snapshot()["categories"]["control"]["keys"]
    assert ctrl["identify"]["count"] == 1
    assert ctrl["identify"]["errors"] == 0


def test_web_thread_lanes_records_exec_stats(monkeypatch):
    clock = iter([100.0, 100.01, 100.02, 100.045, 100.05])
    last = [100.05]
    class _FakeTime:
        @staticmethod
        def monotonic():
            val = next(clock, last[0])
            last[0] = val
            return val
    monkeypatch.setattr(lanes, "time", _FakeTime)
    lanes.configure(dict(lanes.DEFAULT_SIZES), queue_deadline_s=5.0)
    asyncio.run(lanes.run_in_lane("sessions", lambda: "ok"))
    st = lanes.stats()["sessions"]
    assert st["served"] == 1
    assert st["exec_s_sum"] >= 0.02
    assert st["max_exec_s"] >= 0.02
    assert st["wait_s_sum"] >= 0.01


def test_sessions_read_phases_are_registered():
    for phase in (
        "sessions_db_open",
        "sessions_list_query",
        "sessions_count_query",
        "sessions_annotate_kanban",
        "sessions_annotate_other",
    ):
        assert phase in wrs.READ_PHASES


def test_timing_report_script_summarizes_snapshot(tmp_path: Path):
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "hermes_timing_report.py"
    spec = importlib.util.spec_from_file_location("hermes_timing_report", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    et.set_slow_threshold_ms(1.0)
    et.record("http", "GET /api/sessions", wall_ns=150_000_000, ttfb_ns=140_000_000)
    et.record("turn_stages", "llm_api_call", wall_ns=2_500_000_000)
    snap_file = tmp_path / "12345.json"
    snap_file.write_text(json.dumps(la.snapshot()), encoding="utf-8")

    out = mod.summarize_loop_accounting(snap_file, top=10)
    assert "execution_timings.http" in out
    assert "GET /api/sessions" in out
    assert "execution_timings.turn_stages" in out
    assert "llm_api_call" in out
    assert "recent slow_spans" in out


def _rpc_row(method: str) -> dict:
    return et.snapshot()["categories"]["rpc"]["keys"][method]


def test_rpc_dispatch_records_success_error_dict_raise_and_queue():
    from tui_gateway import server

    def ok(rid, _params):
        return server._ok(rid, {"ok": True})

    def err_dict(rid, _params):
        return server._err(rid, 4000, "nope")

    def boom(_rid, _params):
        raise RuntimeError("handler boom")

    server._methods["timing.ok"] = ok
    server._methods["timing.err"] = err_dict
    server._methods["timing.boom"] = boom
    try:
        ok_resp = server._handle_admitted_request(
            {"id": 1, "method": "timing.ok", "params": {}}, queue_ns=40_000_000,
        )
        err_resp = server._handle_admitted_request(
            {"id": 2, "method": "timing.err", "params": {}}, queue_ns=0,
        )
        with pytest.raises(RuntimeError, match="handler boom"):
            server._handle_admitted_request(
                {"id": 3, "method": "timing.boom", "params": {}}, queue_ns=5_000_000,
            )
    finally:
        for name in ("timing.ok", "timing.err", "timing.boom"):
            server._methods.pop(name, None)

    assert "result" in ok_resp
    assert "error" in err_resp
    assert _rpc_row("timing.ok")["count"] == 1
    assert _rpc_row("timing.ok")["errors"] == 0
    assert _rpc_row("timing.ok")["queue_ms_max"] == 40.0
    assert _rpc_row("timing.err")["count"] == 1
    assert _rpc_row("timing.err")["errors"] == 1
    assert _rpc_row("timing.boom")["count"] == 1
    assert _rpc_row("timing.boom")["errors"] == 1
    assert _rpc_row("timing.boom")["queue_ms_max"] == 5.0


def test_rpc_dispatch_records_typed_handler_errors_and_baseexception():
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from tui_gateway import server
    from tui_gateway.session_lifecycle import SessionNotOwned

    def profile(_rid, _params):
        raise server.ProfileUnavailableError("missing profile")

    def unowned(_rid, _params):
        raise SessionNotOwned(SimpleNamespace(reason="SESSION_NOT_OWNED"))

    def cfg(_rid, _params):
        raise ConfigBackendUnavailable("backend down")

    def kbd(_rid, _params):
        raise KeyboardInterrupt

    server._methods["timing.profile"] = profile
    server._methods["timing.unowned"] = unowned
    server._methods["timing.cfg"] = cfg
    server._methods["timing.kbd"] = kbd
    try:
        assert "error" in server._handle_admitted_request(
            {"id": 1, "method": "timing.profile", "params": {}},
        )
        assert "error" in server._handle_admitted_request(
            {"id": 2, "method": "timing.unowned", "params": {}},
        )
        assert "error" in server._handle_admitted_request(
            {"id": 3, "method": "timing.cfg", "params": {}},
        )
        with pytest.raises(KeyboardInterrupt):
            server._handle_admitted_request({"id": 4, "method": "timing.kbd", "params": {}})
    finally:
        for name in ("timing.profile", "timing.unowned", "timing.cfg", "timing.kbd"):
            server._methods.pop(name, None)

    for method in ("timing.profile", "timing.unowned", "timing.cfg", "timing.kbd"):
        row = _rpc_row(method)
        assert row["count"] == 1
        assert row["errors"] == 1


def _perform_api_call(agent, *, spinner=None):
    from agent.turn_api_call import perform_api_call

    return perform_api_call(
        agent,
        api_kwargs={"model": "m"},
        _original_api_kwargs={"model": "m"},
        _llm_middleware_trace=[],
        _moa_prepared_request=None,
        _retry=SimpleNamespace(),
        thinking_spinner=spinner,
        retry_count=0,
        api_call_count=0,
        api_request_id="req",
        effective_task_id="task",
        turn_id="turn",
        interrupted=False,
    )


def _timing_agent(**extra):
    return SimpleNamespace(
        api_mode="chat",
        session_id="s",
        provider="openai",
        model="m",
        platform="",
        base_url="",
        is_subagent=False,
        _fallback_index=0,
        thinking_callback=None,
        _model_request_active=None,
        _pending_redirect_lock=None,
        _pending_redirect=None,
        _has_pending_redirect=lambda: False,
        **extra,
    )


@contextlib.contextmanager
def _llm_call_patches(*, streaming: bool):
    with (
        patch("agent.turn_api_call._should_stream", return_value=streaming),
        patch("agent.provider_retry_deadline.wait_restored", return_value="done"),
        patch("agent.model_routing_request.validate_class_request"),
        patch(
            "hermes_cli.middleware.run_llm_execution_middleware",
            side_effect=lambda request, next_call, **_kw: next_call(request),
        ),
        patch("agent.update_pause_cancel.model_request_in_flight", return_value=contextlib.nullcontext()),
        patch("agent.update_pause_cancel.model_yield_requested", return_value=False),
    ):
        yield


def test_llm_api_call_streaming_records_ttft_once_and_stops_spinner():
    deltas = []

    def stream(_kwargs, on_first_delta=None):
        on_first_delta()
        on_first_delta()
        deltas.append("ok")
        return "ok"

    spinner = SimpleNamespace(stopped=[], stop=lambda msg: spinner.stopped.append(msg))
    agent = _timing_agent(_interruptible_streaming_api_call=stream)
    with _llm_call_patches(streaming=True):
        verdict = _perform_api_call(agent, spinner=spinner)

    assert verdict.action == "fallthrough"
    assert deltas == ["ok"]
    assert spinner.stopped == [""]
    stages = et.snapshot()["categories"]["turn_stages"]["keys"]
    assert stages["llm_ttft"]["count"] == 1
    assert stages["llm_ttft"]["errors"] == 0
    assert stages["llm_api_call"]["count"] == 1
    assert stages["llm_api_call"]["errors"] == 0
    assert stages["llm_api_call"]["ttfb_ms_max"] > 0


def test_llm_api_call_non_streaming_records_zero_ttfb():
    agent = _timing_agent(_interruptible_api_call=lambda *_a, **_k: "ok")
    with _llm_call_patches(streaming=False), patch(
        "agent.relay_llm.execute", return_value="ok",
    ):
        verdict = _perform_api_call(agent)

    assert verdict.action == "fallthrough"
    stages = et.snapshot()["categories"]["turn_stages"]["keys"]
    assert "llm_ttft" not in stages
    assert stages["llm_api_call"]["count"] == 1
    assert stages["llm_api_call"]["errors"] == 0
    assert stages["llm_api_call"]["ttfb_ms_max"] == 0.0


def test_llm_api_call_failure_records_error_and_propagates():
    def boom(_kwargs, on_first_delta=None):
        raise RuntimeError("provider down")

    agent = _timing_agent(_interruptible_streaming_api_call=boom)
    with _llm_call_patches(streaming=True), pytest.raises(RuntimeError, match="provider down"):
        _perform_api_call(agent)

    stages = et.snapshot()["categories"]["turn_stages"]["keys"]
    assert stages["llm_api_call"]["count"] == 1
    assert stages["llm_api_call"]["errors"] == 1
    assert "llm_ttft" not in stages


def test_prompt_turn_records_baseexception_as_turn_total_error():
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from tui_gateway import prompt_turn, server
    from tui_gateway.method_ctx import rebind

    agent = SimpleNamespace(session_id="chat")
    session = dict(
        agent=agent, session_key="chat", history_lock=threading.RLock(), running=True,
    )
    noop = lambda *a, **kw: None

    class Work:
        def start(self, **kw):
            self.target()
            return True

        def abort(self):
            pass

        def cancel(self):
            pass

    def work(target, **kw):
        result = Work()
        result.target = target
        return result

    def prepare(*_a):
        raise ConfigBackendUnavailable("backend down")

    namespace = {name: noop for name in (
        "_emit", "bind_transport", "reset_transport", "_release_turn_scopes",
        "_post_turn_housekeeping", "_run_post_turn_followups", "_clear_inflight_turn",
        "_rearm_carried_pause_watcher", "_emit_settled_session_info",
        "_ensure_session_db_row", "_reopen_routed_session_row", "_recover_turn_exception",
        "_invoke_agent", "_record_stop_notice", "_schedule_refused_turn_retry",
        "_after_complete_turn", "_publish_session_control_snapshot",
        "_goal_followup_after_turn", "_retire_turn_marker",
    )}
    namespace.update(
        threading=threading, time=time, logger=__import__("logging").getLogger(__name__),
        _prepare_session_work=work, _sessions_lock=threading.RLock(), _sessions={},
        _admit_prompt_turn=lambda *a, **kw: ([], agent),
        _session_profile_runtime_scope=lambda s: contextlib.nullcontext(),
        _current_runtime_session_record=__import__("contextvars").ContextVar("turn_timing"),
        _TurnRun=prompt_turn._TurnRun, _record_turn_marker=lambda *a, **kw: "chat",
        _prepare_turn_input=prepare,
        _routing_provenance_db=lambda s: contextlib.nullcontext(None),
        start_synthesized_turn=server.start_synthesized_turn,
        _absorb_turn_result=lambda *a: None,
        _complete_turn_payload=lambda *a: ({}, "", "complete"),
        _result_status=lambda *_a, **_k: "error",
    )
    submit = rebind(prompt_turn._run_admitted_prompt, namespace)
    with pytest.raises(ConfigBackendUnavailable):
        submit(None, "live", session, "A")

    row = et.snapshot()["categories"]["turn_stages"]["keys"]["turn_total"]
    assert row["count"] == 1
    assert row["errors"] == 1
