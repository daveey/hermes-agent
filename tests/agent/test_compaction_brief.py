"""Compaction brief behavior at the real synchronous and prepared/splice entry points."""
from __future__ import annotations

import copy
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import prepared_compaction as pc
from agent.context_compressor import ContextCompressor, SUMMARY_PREFIX
from agent.context_engine import automatic_compaction_status_message
from hermes_cli.plugins import PluginManager
from tests.agent.test_prepared_compaction import _messages, _summary_row


@pytest.fixture
def hooks(monkeypatch):
    manager = PluginManager()
    manager._discovered = True
    monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager", lambda: manager)
    errors = []
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_events._emit",
                        lambda mark, build, **kw: errors.append((mark, build(**kw))))
    return manager, errors


def compressor(prepared=False):
    with patch("agent.context_compressor.get_model_context_length", return_value=40960):
        cc = ContextCompressor(model="test/model", protect_first_n=3, protect_last_n=5, quiet_mode=True)
        cc.context_length = 40960
    cc.threshold_tokens = 20000
    cc.tail_token_budget = 2500
    cc.bind_session_state(None, "brief-session")
    cc._brief_platform, cc._brief_title = "desktop", "Project owner"
    if prepared:
        cc.prepared_compaction = pc.PreparedCompaction()
    return cc


def run(monkeypatch, cc, *, before_adopt=lambda: None):
    prompts = []

    def llm(self, messages, started):
        prompts.append(copy.deepcopy(messages))
        return "## Goal\nContinue task.\n\n## Completed Actions\n1. Verified the previous work.\n\n## Active State\nReady."

    monkeypatch.setattr(ContextCompressor, "_call_summary_llm", llm)
    messages = _messages(30)
    cc.last_prompt_tokens = 19500
    if cc.prepared_compaction is not None:
        agent = SimpleNamespace(context_compressor=cc, compression_enabled=True, api_mode="chat_completions")
        thread = pc.maybe_prepare(agent, messages, origin="tool-batch")
        assert thread is not None
        thread.join(8)
        assert not thread.is_alive()
        assert cc.prepared_compaction._entry is not None
    before_adopt()
    compressed = cc.compress(messages, current_tokens=20001)
    assert len(prompts) == 1
    return prompts[0], _summary_row(compressed)["content"]


@pytest.mark.parametrize("prepared", [False, True])
def test_absent_hook_preserves_prompt_bytes(monkeypatch, hooks, prepared):
    baseline, base_summary = run(monkeypatch, compressor(prepared))
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: None]
    unchanged, summary = run(monkeypatch, compressor(prepared))
    assert unchanged == baseline
    assert summary == base_summary


@pytest.mark.parametrize("prepared", [False, True])
def test_instructions_fresh_appendix_handoff_and_quiet(monkeypatch, hooks, prepared):
    seen, fetched = [], []
    state = {"value": "old-state"}
    secret = "sk-" + "aB9x" * 20

    def appendix():
        fetched.append(state["value"])
        return f"{state['value']} api_key={secret} " + "a" * 5000

    def hook(**kwargs):
        seen.append((kwargs, threading.current_thread().name))
        return {"instructions": f"Preserve exact branches api_key={secret}", "appendix": appendix,
                "framing": "handoff", "quiet": True}

    hooks[0]._hooks["on_compaction_brief"] = [hook]
    cc = compressor(prepared)

    def adopt():
        assert fetched == []
        state["value"] = "fresh-state"

    prompt, summary = run(monkeypatch, cc, before_adopt=adopt)
    assert len(seen) == 1
    kwargs, thread_name = seen[0]
    assert kwargs == {"session_id": "brief-session", "platform": "desktop", "session_title": "Project owner",
                      "origin": "prepared" if prepared else "sync", "approx_tokens": 19500 if prepared else 20001, "threshold_tokens": 20000}
    assert thread_name != threading.current_thread().name
    assert "Preserve exact branches" in prompt[0]["content"]
    assert secret not in str(prompt) and secret not in summary
    assert "redacted" in summary.lower() or "***" in summary
    assert "ACTIVE WORKING BRIEF" in summary and "REFERENCE ONLY" not in summary
    assert "tools remain fully active" in summary
    assert fetched == ["fresh-state"] and "old-state" not in summary
    assert "fresh-state" in summary
    appendix_text = summary.split("CURRENT STATE APPENDIX:\n")[1].split("\n\n[END")[0]
    assert len(appendix_text) <= 4100
    assert automatic_compaction_status_message(cc, phase="compress", default_message="Compacting") is None
    assert not any(mark == "hermes.compaction_brief_hook_error.count" for mark, _ in hooks[1])


@pytest.mark.parametrize("ratio,expected", [(0.1, 10000), (0.75, 15000), (1.0, 20000), (2.0, 20000)])
def test_ratio_is_clamped_lower_only_and_prepare_band_is_relative(monkeypatch, hooks, ratio, expected):
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: {"threshold_ratio": ratio}]
    cc = compressor(True)
    # Policy resolves before trigger comparison, and must not compound on repeated reads.
    assert cc.should_compress(expected - 1) is False
    assert cc.threshold_tokens == expected
    assert cc.should_compress(expected) is True
    assert cc.threshold_tokens == expected
    calls = []
    monkeypatch.setattr(ContextCompressor, "_call_summary_llm", lambda *a: calls.append(True) or "Working checkpoint")
    agent = SimpleNamespace(context_compressor=cc, compression_enabled=True, api_mode="chat_completions")
    cc.last_prompt_tokens = int(expected * (1 - pc.PREPARE_BAND_RATIO)) - 1
    assert pc.maybe_prepare(agent, _messages(30), origin="tool-batch") is None
    cc.last_prompt_tokens += 1
    thread = pc.maybe_prepare(agent, _messages(30), origin="tool-batch")
    assert thread is not None
    thread.join(8)
    assert calls == [True]


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("failure", ["exception", "timeout", "invalid"])
def test_failure_is_unchanged_and_emits_metric(monkeypatch, hooks, prepared, failure):
    baseline, base_summary = run(monkeypatch, compressor(prepared))
    released, finished = threading.Event(), threading.Event()

    def hook(**kw):
        try:
            if failure == "exception":
                raise RuntimeError("plugin broke")
            if failure == "timeout":
                released.wait(10)
                return {"instructions": "must not arrive late", "quiet": True}
            return {"instructions": "must be ignored", "quiet": "invalid"}
        finally:
            finished.set()

    hooks[0]._hooks["on_compaction_brief"] = [hook]
    try:
        prompt, summary = run(monkeypatch, compressor(prepared))
        assert prompt == baseline and summary == base_summary
        assert any(mark == "hermes.compaction_brief_hook_error.count" for mark, fields in hooks[1])
    finally:
        released.set()
        assert finished.wait(5)


def test_quiet_and_ratio_do_not_leak_across_sessions(hooks):
    hooks[0]._hooks["on_compaction_brief"] = [lambda session_id, **kw: (
        {"quiet": True, "threshold_ratio": 0.5} if session_id == "brief-session" else None)]
    cc = compressor()
    assert cc.should_compress(10000)
    assert automatic_compaction_status_message(cc, phase="preflight", default_message="Compacting") is None
    cc.bind_session_state(None, "other-session")
    assert not cc.should_compress(10000)
    assert cc.threshold_tokens == 20000
    assert automatic_compaction_status_message(cc, phase="preflight", default_message="Compacting") == "Compacting"

@pytest.mark.parametrize("field,value", [
    ("instructions", 1), ("framing", "invalid"), ("framing", {}), ("appendix", []),
    ("quiet", 1), ("threshold_ratio", True), ("threshold_ratio", float("nan")),
    ("threshold_ratio", float("inf")), ("threshold_ratio", "0.75"),
])
def test_invalid_directive_drops_all_fields(monkeypatch, hooks, field, value):
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: {"instructions": "NEVER INCLUDE THIS", field: value}]
    prompt, summary = run(monkeypatch, compressor())
    assert "NEVER INCLUDE THIS" not in str(prompt)
    assert summary.startswith(SUMMARY_PREFIX)
    assert any(mark == "hermes.compaction_brief_hook_error.count" for mark, _ in hooks[1])


def test_direct_automatic_status_resolves_policy_before_announcing(hooks):
    seen = []
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or {"quiet": True}]
    cc = compressor()
    assert automatic_compaction_status_message(cc, phase="compress", default_message="Compacting") is None
    assert len(seen) == 1


def test_caps_compose_before_ratio_and_survive_policy_clear(hooks):
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: {"threshold_ratio": .75}]
    cc = compressor()
    cc.should_compress(15000)
    cc.threshold_tokens_cap = 15000
    cc._apply_threshold_tokens_cap()
    assert cc.threshold_tokens == 11250
    cc.bind_session_state(None, "new-session")
    assert cc.threshold_tokens == 15000


@pytest.mark.parametrize("prepared", [False, True])
def test_handoff_survives_metadata_free_rehydration(monkeypatch, hooks, prepared):
    from session_rules.turns import classify_summary_content, _MERGED_SUMMARY_DELIMITER

    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: {"framing": "handoff"}]
    _, summary = run(monkeypatch, compressor(prepared))
    assert classify_summary_content(summary) == "standalone"
    assert classify_summary_content("live tail" + _MERGED_SUMMARY_DELIMITER + summary) == "merged"
    assert "ACTIVE WORKING BRIEF" not in ContextCompressor._strip_summary_prefix(summary)
    assert classify_summary_content("The user quoted this: " + summary) is None


def test_text_caps_are_aggregate_and_appendix_stays_out_of_llm(monkeypatch, hooks):
    hooks[0]._hooks["on_compaction_brief"] = [
        lambda **kw: {"instructions": "A" * 3000, "appendix": "X" * 3000},
        lambda **kw: {"instructions": "B" * 3000, "appendix": lambda: "Y" * 3000},
    ]
    prompt, summary = run(monkeypatch, compressor(True))
    text = prompt[0]["content"].split("COMPACTION BRIEF INSTRUCTIONS:\n")[1]
    assert len(text) == 4000
    assert "X" * 3000 not in str(prompt)
    appendix = summary.split("CURRENT STATE APPENDIX:\n")[1].split("\n\n--- END OF CONTEXT SUMMARY")[0]
    assert len(appendix) == 4000


def test_actual_session_title_and_profile_scope_reach_callback(monkeypatch, hooks, tmp_path):
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    observed = []
    hooks[0]._hooks["on_compaction_brief"] = [
        lambda **kw: observed.append((kw["session_title"], get_hermes_home())) or None,
    ]
    cc = compressor()
    cc._brief_title = "stale hint"
    store = SimpleNamespace(sessions=SimpleNamespace(get_title=lambda sid: "Current title"))
    monkeypatch.setattr(cc, "_store_interface", lambda: store)
    token = set_hermes_home_override(tmp_path)
    try:
        cc.should_compress(20001)
    finally:
        reset_hermes_home_override(token)
    assert observed == [("Current title", tmp_path)]


def test_plugin_discovery_registers_a_supported_brief_hook(monkeypatch, tmp_path, caplog):
    from hermes_cli.plugins import VALID_HOOKS
    from tests.hermes_cli.test_plugins import _make_plugin_dir

    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _make_plugin_dir(home / "plugins", "brief-example", home=home,
                     register_body='ctx.register_hook("on_compaction_brief", lambda **kw: {"quiet": True})')
    manager = PluginManager()
    manager.discover_and_load()
    monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager", lambda: manager)
    assert "on_compaction_brief" in VALID_HOOKS
    assert manager.has_hook("on_compaction_brief")
    cc = compressor()
    assert automatic_compaction_status_message(cc, phase="compress", default_message="Compacting") is None
    assert "registered unknown hook" not in caplog.text


def test_aborted_sync_pass_releases_its_policy_for_next_trigger(monkeypatch, hooks):
    seen = []
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or None]
    cc = compressor()
    monkeypatch.setattr(cc, "_generate_summary", lambda *a, **kw: None)
    monkeypatch.setattr(cc, "_abort_on_summary_failure", lambda *a, **kw: True)
    messages = _messages(30)
    assert cc.compress(messages, current_tokens=20001) == messages
    assert len(seen) == 1
    cc.should_compress(20001)
    assert len(seen) == 2


def test_discarded_prepared_pass_releases_frozen_policy(monkeypatch, hooks):
    seen = []
    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: seen.append(kw) or None]
    monkeypatch.setattr(ContextCompressor, "_call_summary_llm", lambda *a: "A working checkpoint.")
    cc = compressor(True)
    cc.last_prompt_tokens = 19500
    agent = SimpleNamespace(context_compressor=cc, compression_enabled=True, api_mode="chat_completions")
    for _ in range(2):
        thread = pc.maybe_prepare(agent, _messages(30), origin="tool-batch")
        assert thread is not None
        thread.join(8)
        assert not thread.is_alive()
        assert cc.prepared_compaction._entry is not None
        cc.prepared_compaction.discard("test boundary")
    assert len(seen) == 2


@pytest.mark.parametrize("failure", ["invalid", "exception"])
def test_appendix_failure_keeps_the_healthy_summary_and_reports_metric(monkeypatch, hooks, failure):
    def appendix():
        if failure == "exception":
            raise RuntimeError("appendix unavailable")
        return 1

    hooks[0]._hooks["on_compaction_brief"] = [lambda **kw: {"instructions": "Keep exact paths", "appendix": appendix}]
    prompt, summary = run(monkeypatch, compressor(True))
    assert "Keep exact paths" in str(prompt)
    assert summary.startswith(SUMMARY_PREFIX)
    assert "CURRENT STATE APPENDIX" not in summary
    assert any(mark == "hermes.compaction_brief_hook_error.count" for mark, _ in hooks[1])
