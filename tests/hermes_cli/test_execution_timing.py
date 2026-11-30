"""Tests for end-to-end Hermes gateway execution timing instrumentation."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import time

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
