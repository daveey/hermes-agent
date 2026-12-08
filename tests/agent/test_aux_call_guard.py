"""Persist-before-bill and public-only context contracts for optional auxiliary work."""

import copy
import errno
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent.auxiliary_client import AuxCallGuard, extract_public_turns
from agent.think_scrubber import THINK_TAG_NAMES


def test_pending_is_durable_before_call_and_reload_never_replays(tmp_path):
    path = tmp_path / "aux.json"
    guard = AuxCallGuard(path)
    calls = []

    def crash():
        assert json.loads(path.read_text()) == {"one": {"turn": "one", "status": "pending"}}
        calls.append("billed")
        raise SystemExit("process died after dispatch")

    with pytest.raises(SystemExit):
        guard.run("one", crash)
    reloaded = AuxCallGuard(path)
    assert json.loads(path.read_text())["one"]["status"] == "cancelled"
    assert reloaded.run("one", lambda: calls.append("billed twice")) is None
    assert reloaded.run("two", lambda: "new result") == "new result"
    assert reloaded.run("one", lambda: calls.append("old turn replay")) is None
    assert calls == ["billed"]


def test_completed_and_failed_calls_are_not_retried(tmp_path):
    path = tmp_path / "aux.json"
    guard = AuxCallGuard(path)
    assert guard.run("ok", lambda: "result") == "result"

    def fail():
        raise RuntimeError("unknown provider outcome")

    with pytest.raises(RuntimeError, match="unknown provider outcome"):
        guard.run("bad", fail)
    reloaded = AuxCallGuard(path)
    assert reloaded.run("ok", fail) is None
    assert reloaded.run("bad", fail) is None
    assert json.loads(path.read_text()) == {
        "ok": {"turn": "ok", "status": "completed"},
        "bad": {"turn": "bad", "status": "cancelled"},
    }


def test_persistence_failure_prevents_dispatch(tmp_path, monkeypatch):
    from agent.auxiliary import guard as guard_module

    guard = AuxCallGuard(tmp_path / "aux.json")
    calls = []

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(guard_module, "atomic_json_write", fail_write)
    with pytest.raises(OSError, match="disk full"):
        guard.run("one", lambda: calls.append("billed"))
    assert calls == []


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("failure", ["open", "fsync"])
def test_directory_persistence_failure_prevents_dispatch(tmp_path, monkeypatch, failure):
    path = tmp_path / "aux.json"
    guard = AuxCallGuard(path)
    calls, attempts = [], []
    real_open, real_fsync = os.open, os.fsync

    def open_directory(path_arg, flags, *args, **kwargs):
        if failure == "open" and os.fspath(path_arg) == os.fspath(path.parent):
            attempts.append("open")
            raise OSError(errno.EIO, "directory persistence failed")
        return real_open(path_arg, flags, *args, **kwargs)

    def sync_directory(fd):
        if failure == "fsync" and stat.S_ISDIR(os.fstat(fd).st_mode):
            attempts.append("fsync")
            raise OSError(errno.EIO, "directory persistence failed")
        return real_fsync(fd)

    with monkeypatch.context() as patcher:
        patcher.setattr(os, "open", open_directory)
        patcher.setattr(os, "fsync", sync_directory)
        with pytest.raises(OSError, match="directory persistence failed"):
            guard.run("one", lambda: calls.append("billed"))
    assert attempts
    assert calls == []
    assert AuxCallGuard(path).run("one", lambda: calls.append("duplicate")) is None
    assert calls == []


@pytest.mark.parametrize("payload", ["{", "[]", '{"one":{"turn":"other","status":"pending"}}',
                                     '{"one":{"turn":"one","status":"unknown"}}'])
def test_corrupt_receipts_fail_closed(tmp_path, payload):
    path = tmp_path / "aux.json"
    path.write_text(payload)
    with pytest.raises(ValueError):
        AuxCallGuard(path)
    assert path.read_text() == payload


def test_concurrent_callers_dispatch_only_once(tmp_path):
    path = tmp_path / "aux.json"
    first, second = AuxCallGuard(path), AuxCallGuard(path)
    entered, release = Event(), Event()
    calls = []

    def call():
        calls.append("billed")
        entered.set()
        assert release.wait(10)
        return "result"

    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(first.run, "one", call)
        try:
            assert entered.wait(10)
            assert second.run("one", call) is None
        finally:
            release.set()
        assert future.result(timeout=10) == "result"
    assert calls == ["billed"]


def test_reload_cancellation_cannot_be_overwritten_by_late_result(tmp_path):
    path = tmp_path / "aux.json"
    guard = AuxCallGuard(path)

    def late_result():
        AuxCallGuard(path)
        return "stale"

    assert guard.run("one", late_result) is None
    assert json.loads(path.read_text())["one"]["status"] == "cancelled"


def test_extract_public_turns_allowlists_text_and_does_not_mutate():
    messages = [
        {"role": "system", "content": "system secret"},
        {"role": "developer", "content": "project secret"},
        {"role": "tool", "content": "tool secret"},
        {"role": "user", "content": [
            {"type": "text", "text": "public ask"},
            {"type": "image_url", "image_url": {"url": "image secret"}},
            {"type": "tool_result", "text": "tool block secret"},
        ]},
        {"role": "assistant", "channel": "analysis", "content": "analysis secret"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "thinking secret"},
            {"type": "reasoning", "text": "reasoning secret"},
            {"type": "output_text", "text": "public answer"},
        ], "reasoning": "private reasoning", "tool_calls": [{"arguments": "tool arg secret"}]},
        {"role": "user", "content": "<system-reminder>injected secret</system-reminder>next ask"},
    ]
    original = copy.deepcopy(messages)
    assert extract_public_turns(messages) == [
        {"role": "user", "content": "public ask"},
        {"role": "assistant", "content": "public answer"},
        {"role": "user", "content": "next ask"},
    ]
    assert messages == original


@pytest.mark.parametrize("private", [
    "<think>hidden <think>nested</think> still hidden</think>",
    "<THINKING>hidden</THINKING>", "<analysis>hidden</analysis>",
    "<reasoning>hidden</reasoning>", "<think>unterminated hidden",
])
def test_reasoning_is_removed_before_truncation(private):
    assert extract_public_turns([{"role": "assistant", "content": "visible" + private}], max_chars=7) == [
        {"role": "assistant", "content": "visible"},
    ]


@pytest.mark.parametrize("tag", THINK_TAG_NAMES)
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_all_runtime_reasoning_tags_are_private(tag, closed, role):
    # Mixed case, attributes, nesting, and a small budget must not leak reasoning.
    private = f'<{tag.upper()} source="model"><analysis>nested</analysis>private reasoning'
    suffix = f"</{tag.lower()}>tail" if closed else ""
    message = {"role": role, "content": "public\n" + private + suffix}
    expected = "public\ntail" if closed else "public"
    assert extract_public_turns([message]) == [{"role": role, "content": expected}]
    assert extract_public_turns([message], max_chars=4) == [{"role": role, "content": expected[-4:]}]


def test_filter_uses_typed_ask_not_injected_context_and_forces_secret_redaction(monkeypatch):
    monkeypatch.setenv("HERMES_REDACT_SECRETS", "false")
    token = "sk-" + "a" * 48
    turns = extract_public_turns([
        {"role": "user", "content": "ask plus recalled project secret",
         "display_metadata": {"typed_ask": "actual ask"}},
        {"role": "assistant", "content": "Authorization: Bearer " + token},
    ])
    assert turns[0]["content"] == "actual ask"
    assert token not in str(turns)
    assert "project secret" not in str(turns)


def test_context_budget_is_global_and_keeps_recent_text():
    messages = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "newest"}]
    assert extract_public_turns(messages, max_chars=4) == [{"role": "assistant", "content": "west"}]
    assert extract_public_turns(messages, max_chars=0) == []
    assert extract_public_turns(messages, max_chars=-1) == []
    assert extract_public_turns([None, {"role": "user", "content": {"text": "not a public block"}}]) == []


def test_empty_typed_ask_does_not_fall_back_to_private_injection():
    assert extract_public_turns([
        {"role": "user", "content": "injected project secret", "display_metadata": {"typed_ask": ""}},
    ]) == []


@pytest.mark.parametrize("fence", ["<memory-context>private recalled context</memory-context>",
                                 "<memory-context>private unterminated context"])
def test_historical_memory_injection_is_not_public(fence):
    assert extract_public_turns([{"role": "user", "content": "public ask\n" + fence}]) == [
        {"role": "user", "content": "public ask"},
    ]


def test_runtime_scaffolding_is_not_public_and_folded_todos_keep_real_ask():
    from tools.todo_tool import TODO_INJECTION_FOOTER, TODO_INJECTION_HEADER

    messages = [
        {"role": "user", "content": "runtime task secret", "_todo_snapshot_synthetic": True},
        {"role": "assistant", "content": "private summary", "_compressed_summary": True},
        {"role": "user", "content": "public ask\n\n" + TODO_INJECTION_HEADER + "\nprivate todo\n" + TODO_INJECTION_FOOTER},
    ]
    assert extract_public_turns(messages) == [{"role": "user", "content": "public ask"}]


def test_compactor_marked_restatement_is_not_public():
    from agent.message_metadata import mark_inflight_restatement
    from session_rules.turns import _INFLIGHT_TASK_REPLAY_HEADER

    content = _INFLIGHT_TASK_REPLAY_HEADER + "\nreal human ask"
    restatement = {"role": "user", "content": content}
    mark_inflight_restatement(restatement)
    original = copy.deepcopy(restatement)
    assert extract_public_turns([restatement]) == []
    assert restatement == original
    # Provenance, not a human quoting the frame, identifies internal scaffolding.
    assert extract_public_turns([{"role": "user", "content": content}]) == [
        {"role": "user", "content": content},
    ]


def test_live_final_admission_private_retries_are_not_public():
    from types import SimpleNamespace

    from agent.final_admission.runtime import Admission, evaluate_candidate

    class HoldingManager:
        def _run_hook_callbacks(self, hook, callbacks, payload):
            return [{"hold": True, "nudge": "private validation instruction"}]

    messages = [{"role": "user", "content": "public human ask"}]
    agent = SimpleNamespace(_final_admission=Admission(HoldingManager(), (lambda: None,)))
    _, retry = evaluate_candidate(agent, "withheld private draft", messages)
    assert retry
    assert [row["role"] for row in messages] == ["user", "assistant", "user"]
    assert messages[1]["display_kind"] == "hidden"
    original = copy.deepcopy(messages)
    # Inspect live history BEFORE end_turn removes the private retry pair.
    assert extract_public_turns(messages) == [{"role": "user", "content": "public human ask"}]
    assert messages == original
    # Identical unmarked public prose is not excluded by content heuristics.
    quoted = [{"role": row["role"], "content": row["content"]} for row in messages]
    assert extract_public_turns(quoted) == quoted


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("flag", [
    "_empty_recovery_synthetic", "_empty_terminal_sentinel", "_thinking_prefill",
    "_verification_stop_synthetic", "_pre_verify_synthetic", "_final_admission_synthetic",
    "_kanban_stop_synthetic", "_dropped_toolcall_nudge",
])
def test_ephemeral_runtime_rows_are_never_public(role, flag):
    message = {"role": role, "content": "private runtime text", flag: True}
    assert extract_public_turns([message]) == []
    message[flag] = False
    assert extract_public_turns([message]) == [{"role": role, "content": "private runtime text"}]


def test_real_process_death_retains_reservation_and_cancels_on_restart(tmp_path):
    path, bills = tmp_path / "aux.json", tmp_path / "bills"
    script = """
import os
import sys
from pathlib import Path
from agent.auxiliary_client import AuxCallGuard
path, bills = map(Path, sys.argv[1:])
def dispatch():
    bills.write_text('one physical dispatch')
    os._exit(23)
AuxCallGuard(path).run('crashed', dispatch)
"""
    result = subprocess.run([sys.executable, "-c", script, str(path), str(bills)],
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 23, result.stderr
    assert json.loads(path.read_text())["crashed"]["status"] == "pending"
    guard = AuxCallGuard(path)
    assert json.loads(path.read_text())["crashed"]["status"] == "cancelled"
    assert guard.run("crashed", lambda: bills.write_text("duplicate")) is None
    assert bills.read_text() == "one physical dispatch"


def test_terminal_persistence_failure_does_not_allow_rebilling(tmp_path, monkeypatch):
    from agent.auxiliary import guard as guard_module

    path = tmp_path / "aux.json"
    guard, calls = AuxCallGuard(path), []
    real_write = guard_module.atomic_json_write

    def fail_completion(path, state, **kwargs):
        if state["one"]["status"] == "completed":
            raise OSError("lost completion")
        real_write(path, state, **kwargs)

    monkeypatch.setattr(guard_module, "atomic_json_write", fail_completion)
    with pytest.raises(OSError, match="lost completion"):
        guard.run("one", lambda: calls.append("billed"))
    assert json.loads(path.read_text())["one"]["status"] == "pending"
    assert AuxCallGuard(path).run("one", lambda: calls.append("duplicate")) is None
    assert calls == ["billed"]
