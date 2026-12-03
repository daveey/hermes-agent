"""Tests for durable compaction telemetry rollup, session usage fields, and sweeper summary reader."""

from __future__ import annotations

import json
from types import SimpleNamespace

from agent.context_breakdown import read_sweeper_telemetry_summary
from agent.context_compressor import ContextCompressor
from agent.conversation_compression_telemetry import _record_compaction_rollup
from gateway.session_usage import _context, note_compression, seed_compression_count, tui_usage


def test_record_compaction_rollup_and_summary(tmp_path, monkeypatch):
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    summary_path = tmp_path / "agy_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "sweeps_total": 42,
                "sweep_interval_s": 20.0,
                "total_actions": 10,
                "sessions_affected": 5,
                "prestaged_handoffs": 2,
                "prestaged_tokens": 250000,
                "rotations_tokens_saved_total": 100000,
                "session_hits": {"max": 4, "avg": 2.0, "sum": 10, "count": 5},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_SWEEPER_SUMMARY_PATH", str(summary_path))
    (hermes_home / "config.yaml").write_text(
        "telemetry:\n  grafana_url: https://hermes-hub.example.ts.net:8443/\n",
        encoding="utf-8",
    )
    rot_dir = hermes_home / "session-rotate"
    rot_dir.mkdir(parents=True)
    (rot_dir / "metrics.json").write_text(
        json.dumps(
            {
                "rotations_total": 3,
                "handoffs_prestaged_total": 5,
                "rotation_tokens_saved_total": 300000,
                "per_session": {"sess-1": {"hits": 2, "rotations": 1, "tokens_saved": 120000}},
            }
        ),
        encoding="utf-8",
    )

    comp = ContextCompressor.__new__(ContextCompressor)
    comp.compression_count = 1
    comp.compaction_tokens_reclaimed = 0
    comp.last_compaction_tokens_reclaimed = 0
    agent = SimpleNamespace(session_id="sess-1", model="test-model")

    _record_compaction_rollup(
        agent,
        comp,
        {
            "session_id": "sess-1",
            "tokens_before": 100_000,
            "tokens_after": 60_000,
            "tokens_reclaimed": 40_000,
            "prepared_summary": True,
        },
    )
    _record_compaction_rollup(
        agent,
        comp,
        {
            "session_id": "sess-1",
            "tokens_before": 60_000,
            "tokens_after": 35_000,
            "tokens_reclaimed": 25_000,
            "prepared_summary": False,
        },
    )
    assert comp.compaction_tokens_reclaimed == 65_000
    assert comp.last_compaction_tokens_reclaimed == 25_000

    _record_compaction_rollup(
        SimpleNamespace(session_id="sess-2", model="test-model"),
        comp,
        {
            "session_id": "sess-2",
            "tokens_before": 80_000,
            "tokens_after": 30_000,
            "tokens_reclaimed": 50_000,
            "prepared_summary": False,
        },
    )

    # Switching session_id on the compressor resets the live per-session counter.
    assert comp.compaction_tokens_reclaimed == 50_000
    assert comp.last_compaction_tokens_reclaimed == 50_000

    summary = read_sweeper_telemetry_summary(session_id="sess-1")
    assert summary is not None
    assert summary["session_reclaimed"] == 185_000
    assert summary["session_compactions"] == 2
    assert summary["compactions_total"] == 3
    assert summary["tokens_reclaimed_total"] == 115_000
    assert summary["prepared_hits_total"] == 1
    assert summary["sessions_affected"] == 2
    assert summary["session_hits_max"] == 2
    assert summary["rotations_total"] == 3
    assert summary["rotation_tokens_saved_total"] == 300_000
    assert summary["agy_sweeper"]["sweeps_total"] == 42
    assert summary["grafana_url"] == "https://hermes-hub.example.ts.net:8443/d/hermes-sweeper?from=now-24h"

    # Embedded userinfo in grafana_url must be rejected.
    (hermes_home / "config.yaml").write_text(
        "telemetry:\n  grafana_url: https://user:secret@hermes-hub.example.ts.net:8443\n",
        encoding="utf-8",
    )
    sanitized = read_sweeper_telemetry_summary(session_id="sess-1")
    assert sanitized is not None
    assert "grafana_url" not in sanitized


def test_session_usage_carries_and_projects_reclaimed_tokens():
    comp = SimpleNamespace(
        last_prompt_tokens=40_000,
        last_real_prompt_tokens=40_000,
        context_length=200_000,
        _config_context_length=200_000,
        compression_count=2,
        compaction_tokens_reclaimed=90_000,
        last_compaction_tokens_reclaimed=45_000,
    )
    agent = SimpleNamespace(context_compressor=comp)

    ctx = _context(agent, comp)
    assert ctx["compaction_tokens_reclaimed"] == 90_000
    assert ctx["last_compaction_tokens_reclaimed"] == 45_000

    usage = tui_usage(ctx)
    assert usage["compressions"] == 2
    assert usage["compaction_tokens_reclaimed"] == 90_000
    assert usage["last_compaction_tokens_reclaimed"] == 45_000

    zero_usage = tui_usage(_context(None, None) | {"context_source": "provider_usage"})
    assert "compaction_tokens_reclaimed" not in zero_usage

    live = SimpleNamespace(compression_count=0, compaction_tokens_reclaimed=0)
    authority = SimpleNamespace(agent=lambda ref: agent)
    note_compression(authority, "ref-1", live)
    assert live.compression_count == 3
    assert live.compaction_tokens_reclaimed == 90_000

    successor = SimpleNamespace(context_compressor=SimpleNamespace(compression_count=0, compaction_tokens_reclaimed=0))
    seed_compression_count(live, successor)
    assert successor.context_compressor.compaction_tokens_reclaimed == 90_000


def test_tui_server_get_usage_and_eviction_count_preservation(tmp_path, monkeypatch):
    from tui_gateway.server import _get_usage

    comp = SimpleNamespace(
        last_prompt_tokens=30_000,
        last_real_prompt_tokens=30_000,
        context_length=200_000,
        compression_count=2,
        compaction_tokens_reclaimed=75_000,
        last_compaction_tokens_reclaimed=25_000,
    )
    agent = SimpleNamespace(
        model="m",
        session_input_tokens=10,
        session_output_tokens=5,
        session_reasoning_tokens=0,
        session_prompt_tokens=10,
        session_completion_tokens=5,
        session_total_tokens=15,
        session_api_calls=1,
        context_compressor=comp,
    )
    embedded = _get_usage(agent)
    assert embedded["compressions"] == 2
    assert embedded["compaction_tokens_reclaimed"] == 75_000
    assert embedded["last_compaction_tokens_reclaimed"] == 25_000

    hermes_home = tmp_path / "hermes"
    cache_dir = hermes_home / "cache"
    cache_dir.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    pre_per = {f"old-{i}": {"count": 1, "reclaimed": 1000, "at": i} for i in range(500)}
    (cache_dir / "compaction_telemetry.json").write_text(
        json.dumps({"per_session": pre_per, "compactions_total": 500}),
        encoding="utf-8",
    )
    _record_compaction_rollup(
        SimpleNamespace(session_id="new-501", model="m"),
        comp,
        {"session_id": "new-501", "tokens_reclaimed": 5000},
    )
    rolled = json.loads((cache_dir / "compaction_telemetry.json").read_text(encoding="utf-8-sig"))
    assert len(rolled["per_session"]) == 500
    assert rolled["evicted_sessions_count"] == 1
    assert rolled["sessions_affected"] == 501


def test_micro_compaction_rollup_and_logging_shutdown_and_quiet_load(tmp_path, monkeypatch, caplog):
    import copy
    import logging
    import sys

    from agent.micro_compaction import MicroCompactionMixin
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    from hermes_logging import _NonFormattingQueueHandler

    hermes_home = tmp_path / "hermes_micro"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    class _FakeMicro(MicroCompactionMixin):
        model = "test-main"
        summary_model = "test-aux"
        _threshold_tokens = 100_000
        _resolved_context_length = 200_000
        _micro_compact_rolling_summary = "rolled"
        _micro_compact_cursor = 2
        _micro_compact_passes = 0
        _micro_compact_tokens_saved_total = 0
        _session_id = "micro-sess-1"

    m = _FakeMicro()
    m._emit_micro_compaction_telemetry(
        outcome="absorbed",
        messages_before=10,
        messages_after=6,
        tokens_before=40_000,
        tokens_after=28_000,
    )
    rolled = json.loads((hermes_home / "cache" / "compaction_telemetry.json").read_text(encoding="utf-8-sig"))
    assert rolled["compactions_total"] == 1
    assert rolled["tokens_reclaimed_total"] == 12_000
    assert rolled["sessions_affected"] == 1

    # Shutdown meta_path=None guard skips copy.copy instead of raising ImportError
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", (), None)
    monkeypatch.setattr(sys, "meta_path", None)
    monkeypatch.setattr(copy, "copy", lambda _: (_ for _ in ()).throw(ImportError("sys.meta_path is None")))
    assert _NonFormattingQueueHandler(queue=None).prepare(rec) is rec  # type: ignore[arg-type]

    # Load-time baseline policy probe ("") denies quietly at DEBUG rather than INFO spam
    (hermes_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    manifest = PluginManifest(name="quiet-plug", source="user", key="quiet-plug")
    ctx = PluginContext(manifest, PluginManager())
    with caplog.at_level(logging.INFO, logger="hermes_cli.plugin_capabilities"):
        assert ctx._tool_override_allowed("") is False
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and "capability_check" in r.getMessage()]


def test_compaction_reclaimed_fields_filters_invalid_and_zero_counts():
    from agent.context_breakdown import compaction_reclaimed_fields, positive_int
    from tui_gateway.server import _get_usage

    assert [positive_int(v) for v in (True, False, 0, -5, "10", 42)] == [0, 0, 0, 0, 0, 42]

    zero_comp = SimpleNamespace(
        last_prompt_tokens=10_000, context_length=200_000,
        compression_count=0, compaction_tokens_reclaimed=5_000, last_compaction_tokens_reclaimed=5_000,
    )
    assert compaction_reclaimed_fields(zero_comp) == {}
    assert "compaction_tokens_reclaimed" not in _context(None, zero_comp)

    bad_vals = SimpleNamespace(
        last_prompt_tokens=10_000, last_real_prompt_tokens=10_000, context_length=200_000,
        compression_count=1, compaction_tokens_reclaimed=True, last_compaction_tokens_reclaimed=-10,
    )
    assert compaction_reclaimed_fields(bad_vals) == {}
    embedded = _get_usage(SimpleNamespace(model="m", context_compressor=bad_vals))
    assert "compaction_tokens_reclaimed" not in embedded
    assert "last_compaction_tokens_reclaimed" not in embedded
