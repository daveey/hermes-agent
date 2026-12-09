"""Tests for the unattended report_harness_problem tool."""
from __future__ import annotations

import json
import threading

import pytest

from tools.harness_problem_tool import (
    HARNESS_PROBLEM_CATEGORIES,
    check_harness_problem_mode,
    report_harness_problem,
)
from tools.registry import discover_builtin_tools, registry
from tools.toolsets import resolve_toolset


def test_registered_in_kanban_toolset():
    discover_builtin_tools()
    assert "report_harness_problem" in registry.get_all_tool_names()
    assert registry.get_toolset_for_tool("report_harness_problem") == "kanban"
    assert "report_harness_problem" in resolve_toolset("kanban")


def test_dispatch_writes_jsonl_to_env_override(tmp_path, monkeypatch):
    discover_builtin_tools()
    log_file = tmp_path / "friction.jsonl"
    monkeypatch.setenv("HERMES_FRICTION_LOG", str(log_file))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "card-123")
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-456")

    raw = registry.dispatch(
        "report_harness_problem",
        {
            "category": "credential",
            "symptom": "GitHub token expired during push",
            "tool_or_path": "terminal",
            "evidence": "HTTP 401 Bad credentials",
        },
    )
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["recorded"] is True
    assert payload["category"] == "credential"
    assert payload["path"] == str(log_file)

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["category"] == "credential"
    assert rec["symptom"] == "GitHub token expired during push"
    assert rec["tool_or_path"] == "terminal"
    assert rec["evidence"] == "HTTP 401 Bad credentials"
    assert rec["task_id"] == "card-123"
    assert rec["session_id"] == "sess-456"
    assert rec["ts"].endswith("Z")


def test_defaults_to_hermes_home_logs_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_FRICTION_LOG", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    raw = report_harness_problem(category="environment", symptom="pytest missing in PATH")
    payload = json.loads(raw)
    assert payload["ok"] is True
    expected = tmp_path / "logs" / "harness-friction.jsonl"
    assert expected.is_file()
    rec = json.loads(expected.read_text(encoding="utf-8").strip())
    assert rec["category"] == "environment"
    assert rec["symptom"] == "pytest missing in PATH"


def test_unknown_category_normalizes_and_empty_symptom_rejected(tmp_path, monkeypatch):
    log_file = tmp_path / "friction.jsonl"
    monkeypatch.setenv("HERMES_FRICTION_LOG", str(log_file))

    bad = json.loads(report_harness_problem(category="tool_failure", symptom="   "))
    assert bad["ok"] is False
    assert not log_file.exists()

    ok = json.loads(report_harness_problem(category="weird_custom", symptom="unexpected state"))
    assert ok["ok"] is True
    assert ok["category"] == "other"
    rec = json.loads(log_file.read_text(encoding="utf-8").strip())
    assert rec["category"] == "other"


@pytest.mark.parametrize("trim", [False, True])
def test_concurrent_appends_produce_valid_jsonl(tmp_path, monkeypatch, trim):
    log_file = tmp_path / "concurrent.jsonl"
    monkeypatch.setenv("HERMES_FRICTION_LOG", str(log_file))
    if trim:
        monkeypatch.setenv("HERMES_FRICTION_LOG_MAX_BYTES", "32768")
        log_file.write_bytes(b"{}\n" * 11000)

    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            cat = HARNESS_PROBLEM_CATEGORIES[idx % len(HARNESS_PROBLEM_CATEGORIES)]
            res = json.loads(report_harness_problem(category=cat, symptom=f"event-{idx}"))
            assert res["ok"] is True
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    lines = log_file.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    events = [record for record in records if record]
    assert len(events) == 16
    symptoms = {record["symptom"] for record in events}
    assert symptoms == {f"event-{i}" for i in range(16)}


def test_check_fn_gated_on_unattended_or_kanban(monkeypatch):
    monkeypatch.delenv("HERMES_FRICTION_LOG", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.setattr("tools.kanban_tools._check_kanban_mode", lambda: False)

    assert check_harness_problem_mode() is False

    monkeypatch.setenv("HERMES_FRICTION_LOG", "/tmp/test-friction.jsonl")
    assert check_harness_problem_mode() is True

    monkeypatch.delenv("HERMES_FRICTION_LOG", raising=False)
    monkeypatch.setattr("tools.kanban_tools._check_kanban_mode", lambda: True)
    assert check_harness_problem_mode() is True


def test_tool_or_path_redacts_secrets_but_preserves_normal_paths(tmp_path, monkeypatch):
    log_file = tmp_path / "redact.jsonl"
    monkeypatch.setenv("HERMES_FRICTION_LOG", str(log_file))

    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz12"
    report_harness_problem(
        category="credential",
        symptom="curl failed",
        tool_or_path=f"curl -H 'Authorization: Bearer {secret}' https://api.github.com/user",
    )
    report_harness_problem(
        category="missing_file",
        symptom="file missing",
        tool_or_path="/home/ubuntu/code/hermes/agent/budget_footer.py",
    )

    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert secret not in records[0]["tool_or_path"]
    assert records[1]["tool_or_path"] == "/home/ubuntu/code/hermes/agent/budget_footer.py"


@pytest.mark.parametrize("cap", [None, "1024", "bad", "0", "-1"])
def test_retention_keeps_complete_recent_records_on_same_inode(tmp_path, monkeypatch, cap):
    from tools.harness_problem_tool import _append_jsonl_atomic

    monkeypatch.delenv("HERMES_FRICTION_LOG_MAX_BYTES", raising=False)
    if cap is not None:
        monkeypatch.setenv("HERMES_FRICTION_LOG_MAX_BYTES", cap)
    limit = 1024 if cap == "1024" else 2 * 1024 * 1024
    path = tmp_path / "friction.jsonl"
    line = (json.dumps({"symptom": "雪" * 40}, ensure_ascii=False) + "\n").encode()
    path.write_bytes(line * (limit // len(line) + 1))
    inode = path.stat().st_ino
    for i in range(24):
        _append_jsonl_atomic(path, {"event": i, "text": "雪" * 40})
        records = [json.loads(row) for row in path.read_bytes().splitlines()]
        assert records[-1] == {"event": i, "text": "雪" * 40}
        if i == 0:
            original = line * (limit // len(line) + 1)
            assert path.read_bytes().startswith(original[-(limit // 2):].partition(b"\n")[2])
            assert len(records) > 1
        assert all(r.get("symptom", r.get("text")) == "雪" * 40 for r in records)
        assert path.stat().st_size <= limit + 256
        assert path.stat().st_ino == inode


def test_retention_does_not_trim_at_cap(tmp_path, monkeypatch):
    from tools.harness_problem_tool import _append_jsonl_atomic

    path = tmp_path / "friction.jsonl"
    original = b'{"old": true}\n'
    path.write_bytes(original)
    monkeypatch.setenv("HERMES_FRICTION_LOG_MAX_BYTES", str(len(original)))
    _append_jsonl_atomic(path, {"new": True})
    assert path.read_bytes() == original + b'{"new": true}\n'
