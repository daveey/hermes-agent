"""Behavior contracts for toolperf JSONL migration (offline, no live agent calls)."""

import json
import sys
from types import SimpleNamespace

import pytest

from evals.toolperf_abeval import ab_eval
from evals.toolperf_abeval.checks import check_success


@pytest.fixture(autouse=True)
def base_interpreter_for_venv_configuration(monkeypatch):
    # venv writes realpath(sys.executable) into pyvenv.cfg. A PM generation's
    # lexical executable can traverse a different installed-home symlink; use
    # the same interpreter's base executable so sandbox setup reads only its
    # exempt installation, never foreign Hermes state. No model process runs.
    monkeypatch.setattr(sys, "executable", sys._base_executable)


@pytest.fixture
def sandbox(tmp_path):
    ab_eval.make_sandbox(tmp_path)
    return tmp_path


@pytest.mark.parametrize("case_id,output", [
    ("err_python_env", "VALUE=ENV_OK_4477"),
    ("err_replay_patch", "CONFIG_OK_881"),
    ("err_ambiguous_edit", "HANDLERS_OK_552"),
    ("err_case_search", "client.go settings.ini"),
    ("err_hidden_search", ".secrets/rotation.cfg docs/ops.md"),
    ("err_big_output", "UNIQUE_TOKEN=tok_9f31c_middle"),
    ("err_multi_dir", "DONE"),
    ("err_inline_script", "SUM=21,341,334,000"),
    ("err_big_file_read", "ANOMALY: checksum drift detected in shard 7 (code X99Q)"),
])
def test_migrated_trap_success_and_failure_semantics(sandbox, case_id, output):
    cases = {case.id: case for case in ab_eval.load_cases()}
    expected = cases[case_id].expected
    work = sandbox
    versions = work / "proj/versions.txt"
    if case_id == "err_multi_dir":
        assert not check_success(expected, output, work)
        versions.write_text("1.4.2,0.9.7,3.2.1\n", encoding="utf-8-sig")
    assert check_success(expected, output, work)
    if case_id == "err_multi_dir":
        # Historical success checks disk state, not the model's DONE text.
        assert check_success(expected, "wrong reply", work)
        versions.write_text("wrong order", encoding="utf-8")
        assert not check_success(expected, output, work)
    else:
        assert not check_success(expected, "wrong reply", work)
    if case_id == "err_replay_patch":
        (work / "proj/config.py").write_text("RETRY_LIMIT = 30\nRETRY_LIMIT = 30\n", encoding="utf-8")
        assert not check_success(expected, output, work)


def test_sandbox_traps_remain_real_and_resettable(sandbox):
    proj = sandbox / "proj"
    assert (proj / "config.py").read_text() == "RETRY_LIMIT = 30\nBACKOFF = 2\n"
    assert (proj / "handlers.py").read_text().count("timeout = 10") == 3
    assert "SECRET_ROTATION_KEY" in (proj / ".secrets/rotation.cfg").read_text()
    assert "SECRET_ROTATION_KEY" in (proj / "docs/ops.md").read_text()
    records = (proj / "records.log").read_text().splitlines()
    assert [line for line in records if line.startswith("ANOMALY:")] == [records[4200]]
    assert "X99Q" in records[4200]
    assert "PRIMARY_ENDPOINT" in (proj / "settings.ini").read_text()
    assert "PrimaryEndpoint" in (proj / "client.go").read_text()
    (proj / "stale.txt").write_text("should be reset", encoding="utf-8")
    ab_eval.make_sandbox(sandbox)
    assert not (proj / "stale.txt").exists()
    assert any((proj / "venv").rglob("miniyaml.py"))


@pytest.mark.parametrize("spec", [
    {"kind": "shell", "value": "touch marker"},
    {"kind": "file_contains", "path": "../outside.txt", "value": "marker"},
    {"kind": "text_contains", "value": "x", "command": "touch marker"},
])
def test_toolperf_checks_do_not_execute_dataset_code_or_escape_sandbox(tmp_path, spec):
    with pytest.raises(ValueError):
        check_success({"checks": [spec]}, "x", tmp_path / "sandbox")
    assert not (tmp_path / "marker").exists()


def test_run_keeps_invocation_prompt_resume_and_trace_metric_semantics(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ab_eval, "ROOT", tmp_path)
    monkeypatch.setattr(ab_eval, "HOME", tmp_path / "home")
    observed = []

    def fake_run(argv, **kwargs):
        observed.append((argv, kwargs))
        return SimpleNamespace(stdout="VALUE=ENV_OK_4477\n", returncode=0)

    monkeypatch.setattr(ab_eval.subprocess, "run", fake_run)
    ab_eval.run("baseline", "fixture/model", 1, "/fixture/tree", ["err_python_env"])
    assert len(observed) == 1
    argv, kwargs = observed[0]
    assert argv[1:5] == ["-m", "hermes_cli.main", "chat", "--query"]
    case = next(case for case in ab_eval.load_cases() if case.id == "err_python_env")
    assert argv[5] == case.prompt.replace("{WORK}", str(kwargs["cwd"]))
    assert argv[6:] == ["--quiet", "--max-turns", "30", "--accept-hooks", "--model", "fixture/model"]
    assert kwargs["env"]["PYTHONPATH"] == "/fixture/tree"
    assert kwargs["timeout"] == 600
    meta = tmp_path / "results/fixture_model/baseline/meta.jsonl"
    record = json.loads(meta.read_text())
    assert record["run_id"] == "err_python_env-r0"
    assert record["tail"] == "VALUE=ENV_OK_4477"
    ab_eval.run("baseline", "fixture/model", 1, "/fixture/tree", ["err_python_env"])
    assert len(observed) == 1
    trace = meta.with_name("err_python_env-r0.atof.jsonl")
    trace.write_text("\n".join(json.dumps(event) for event in [
        {"kind": "scope", "category": "llm", "scope_category": "end"},
        {"kind": "scope", "category": "tool", "scope_category": "start", "name": "terminal"},
        {"kind": "scope", "category": "tool", "scope_category": "end", "name": "terminal",
         "data": "failed", "metadata": {"status": "error"}},
        {"kind": "scope", "category": "tool", "scope_category": "start", "name": "terminal"},
    ]) + "\n", encoding="utf-8")
    assert ab_eval.score_run(trace) == {"llm": 1, "tools": 2, "errs": 1, "retries": 1, "kb": 0}
    ab_eval.report(["fixture/model"])
    report = capsys.readouterr().out
    assert "err_python_env" in report
    assert "100%" in report


def test_legacy_startup_crash_policy_is_not_silently_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(ab_eval, "ROOT", tmp_path)
    monkeypatch.setattr(ab_eval.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        stdout="", returncode=1))
    ab_eval.run("baseline", "fixture", 1, "/fixture/tree", ["err_python_env"])
    assert not (tmp_path / "results/fixture/baseline/meta.jsonl").exists()
