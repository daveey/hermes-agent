"""Unit tests for turn-1 startup latency optimizations."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def test_refresh_mcp_tools_between_turns_short_circuits_when_unchanged(monkeypatch):
    import sys
    from agent import turn_context
    from tools.registry import registry
    from tools.toolsets import tool_selection_key

    called = {"refresh": 0}

    def _spy_refresh(agent, **_kwargs):
        called["refresh"] += 1
        return set()

    monkeypatch.setitem(sys.modules, "tools.mcp.client", SimpleNamespace())
    monkeypatch.setattr("tools.mcp.discovery.has_registered_mcp_tools", lambda: True)
    monkeypatch.setattr("agent.tool_snapshot.refresh_agent_mcp_tools", _spy_refresh)

    agent = SimpleNamespace(
        tools=[{"type": "function", "function": {"name": "read_file"}}],
        valid_tool_names={"read_file"},
        enabled_toolsets=["file"],
        disabled_toolsets=None,
        _tool_snapshot_generation=registry._generation,
        _tool_snapshot_selection=tool_selection_key(["file"], None),
    )

    # Unchanged generation + selection -> O(1) skip (avoids redundant turn-1 tools.deferral)
    turn_context._refresh_mcp_tools_between_turns(agent)
    assert called["refresh"] == 0

    # Registry generation bump -> runs refresh
    agent._tool_snapshot_generation = registry._generation - 1
    turn_context._refresh_mcp_tools_between_turns(agent)
    assert called["refresh"] == 1

    # Selection change -> runs refresh
    agent._tool_snapshot_generation = registry._generation
    agent.enabled_toolsets = ["file", "terminal"]
    turn_context._refresh_mcp_tools_between_turns(agent)
    assert called["refresh"] == 2


def test_stamp_api_content_sidecar_handles_capability_unsupported_without_warning(caplog):
    from agent.turn_context import _stamp_api_content_sidecar
    from persistence.core.errors import CapabilityUnsupported

    fake_db = MagicMock()
    fake_db.set_message_api_content.side_effect = CapabilityUnsupported("aurora:messages.set_message_api_content")

    agent = SimpleNamespace(
        session_id="sess-aurora-1",
        _session_db=fake_db,
        persistence=None,
        _session_persist_lock=threading.Lock(),
    )
    messages = [{"role": "user", "content": "hello", "_row_id": 42}]

    with caplog.at_level(logging.DEBUG, logger="agent.turn_context"):
        _stamp_api_content_sidecar(
            agent,
            messages,
            0,
            ext_prefetch_cache="recalled memory",
            plugin_user_context="",
            preflight_compressed=False,
        )

    assert messages[0]["api_content"]
    assert fake_db.set_message_api_content.called
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == []


def test_harness_telemetry_async_runs_off_calling_thread_and_coalesces():
    from agent.harness_telemetry import record_harness_telemetry_async

    done = threading.Event()
    caller_tid = threading.get_ident()
    worker_tids: list[int] = []

    def _patch(session_id, metadata):
        worker_tids.append(threading.get_ident())
        done.set()

    db = SimpleNamespace(patch_session_model_config=_patch)
    agent = SimpleNamespace(
        _cached_system_prompt="system prompt text",
        _session_db=db,
        persistence=None,
        session_id="sess-async-1",
        tools=[{"type": "function", "function": {"name": "terminal"}}],
    )

    record_harness_telemetry_async(agent)
    assert done.wait(timeout=5.0)
    assert len(worker_tids) == 1
    assert worker_tids[0] != caller_tid

    # Wait briefly for the worker to release lock and record fast_key
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not hasattr(agent, "_harness_telemetry_fast_key"):
        time.sleep(0.01)

    # Second call with unchanged prompt/tools/session_id is skipped immediately
    record_harness_telemetry_async(agent)
    assert len(worker_tids) == 1


def test_build_turn_context_runs_owner_notices_and_memory_prefetch_concurrently(monkeypatch):
    from agent import turn_context

    notice_started = threading.Event()
    memory_started = threading.Event()
    both_concurrent = {"ok": False}

    def _fake_owner_notices(_agent):
        notice_started.set()
        if memory_started.wait(timeout=1.0):
            both_concurrent["ok"] = True
        return "[owner notice]"

    def _fake_memory_prefetch(_agent, *_args, **_kwargs):
        memory_started.set()
        if notice_started.wait(timeout=1.0):
            both_concurrent["ok"] = True
        return "[memory prefetch]"

    monkeypatch.setattr("agent.card_notices.context.owner_notice_context", _fake_owner_notices)
    monkeypatch.setattr(turn_context, "_memory_turn_start_and_prefetch", _fake_memory_prefetch)
    monkeypatch.setattr(turn_context, "_refresh_mcp_tools_between_turns", lambda _a: None)
    monkeypatch.setattr(turn_context, "_publish_runtime_main", lambda _a: None)
    monkeypatch.setattr(turn_context, "_ensure_session_row", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "_persist_turn_start", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "_maybe_title_session_at_turn_start", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "stage_skills_index_note", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "refresh_warm_prompt", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "recover_rotated_compression_session", lambda _a: None)
    monkeypatch.setattr(turn_context, "maybe_upgrade_cache_tier", lambda _a: None)
    monkeypatch.setattr(turn_context, "bind_image_token_cost", lambda _a: None)
    monkeypatch.setattr(turn_context, "_hydrate_from_history", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "_collect_pre_llm_call_context", lambda *_a, **_kw: "")
    monkeypatch.setattr(turn_context, "_bind_interrupt_scope", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "_tick_memory_nudge", lambda _a: False)
    monkeypatch.setattr(turn_context, "_emit_reaction", lambda *_a, **_kw: None)
    monkeypatch.setattr(turn_context, "_reset_per_turn_agent_state", lambda _a: None)
    monkeypatch.setattr("agent.bot_chain.on_turn_start", lambda *_a, **_kw: None)
    monkeypatch.setattr("agent.fallback_notice.surface_hidden_fallback", lambda _a: None)
    monkeypatch.setattr("agent.delegation_backends.apply_requested_tool_rebuild", lambda _a: False)
    monkeypatch.setattr("tools.message_agent_tool.ensure_message_agent_tool", lambda _a: None)
    monkeypatch.setattr(
        "agent.turn_context_compaction.run_turn_start_compaction",
        lambda _a, **kw: SimpleNamespace(
            messages=kw["messages"],
            active_system_prompt=kw["active_system_prompt"],
            conversation_history=kw["conversation_history"],
            current_turn_user_idx=kw["current_turn_user_idx"],
            compressed=False,
            blocked=False,
        ),
    )

    agent = SimpleNamespace(
        session_id="sess-concurrent-1",
        model="claude-sonnet-4-6",
        provider="anthropic",
        platform="gui",
        quiet_mode=True,
        api_mode="anthropic_messages",
        _cached_system_prompt="sys",
        _memory_manager=object(),
        _user_turn_count=0,
        _session_db=None,
        _restore_primary_runtime=lambda: None,
        _pending_fallback_notice=None,
        _turn_start_monotonic=None,
        _last_user_message_tokens=0,
        _tool_guardrails=SimpleNamespace(reset_for_turn=lambda: None),
        iteration_budget=SimpleNamespace(reset=lambda: None),
        run_budget_seconds=None,
    )

    ctx = turn_context.build_turn_context(
        agent,
        user_message="check status",
        system_message=None,
        conversation_history=[],
        task_id="task-1",
        stream_callback=None,
        persist_user_message=None,
        restore_or_build_system_prompt=lambda *_a, **_kw: None,
        install_safe_stdio=lambda: None,
        sanitize_surrogates=lambda s: s,
        summarize_user_message_for_log=lambda s: str(s),
        set_session_context=lambda _sid: None,
        set_current_write_origin=lambda _o: None,
        ra=SimpleNamespace(),
    )

    assert both_concurrent["ok"] is True
    assert ctx.ext_prefetch_cache == "[memory prefetch]"
    assert "[owner notice]" in ctx.plugin_user_context
