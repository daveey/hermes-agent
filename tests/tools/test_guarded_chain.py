"""V1 contracts through the real registry, dispatch hooks and native local shell."""

import json
import subprocess

import pytest

from tools import calls, terminal_tool as terminal
from tools.guarded_chain import tool
from tools.guarded_chain.models import parse_steps
from tools.guarded_chain.runtime import current_step
from tools.registry import registry
from terminal_backends.local import LocalEnvironment


@pytest.fixture
def native(tmp_path, monkeypatch):
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    config = terminal._get_env_config()
    config.update(env_type="local", cwd=str(tmp_path), timeout=30)
    monkeypatch.setattr(terminal, "_get_env_config", lambda: config)
    monkeypatch.setattr(terminal, "_acquire_env", lambda *_a, **_kw: env)
    terminal.record_session_cwd("chain-test", str(tmp_path))
    yield tmp_path
    terminal.record_session_cwd("chain-test", None)
    env.cleanup()


def run(steps):
    return json.loads(registry.dispatch("run_guarded_chain", {"steps": steps}, session_id="chain-test", task_id="chain-test"))


def step(command, **guard):
    return {"name": command[:30], "command": command, "guard": guard}


def test_all_pass_compact_receipts_and_durable_spans(native):
    result = run([step("printf first"), step("printf second")])
    assert result["success"] is True
    assert result["step_count"] == 2
    assert all("output" not in receipt for receipt in result["receipts"])
    from pathlib import Path
    spans = [json.loads(line) for line in Path(result["trace_path"]).read_text().splitlines()]
    assert spans[0]["session_id"] == "chain-test"
    for index, span in enumerate(spans[1:]):
        assert span["execution_mode"] == "guarded_replay"
        assert span["chain_id"] == result["chain_id"]
        assert span["step_index"] == index
        assert span["guard_passed"] is True
    assert current_step() is None


def test_mid_chain_stops_with_full_separate_output(native):
    result = run([step("true"), step("printf 'failed stdout'; printf 'bad stderr' >&2; exit 7"),
                  step("touch should-not-exist")])
    assert result["success"] is False
    assert result["step_count"] == 2
    assert result["failed_step"]["stdout"] == "failed stdout"
    assert result["failed_step"]["stderr"] == "bad stderr"
    assert result["failed_step"]["exit_code"] == 7
    assert result["failed_step"]["guard_passed"] is False
    assert not (native / "should-not-exist").exists()


@pytest.mark.parametrize("guard,command,passed", [
    ({"stdout_regex": "^hello$"}, "printf hello", True),
    ({"stdout_regex": "hello"}, "printf hello >&2", False),
    ({"stderr_not_regex": "ERROR"}, "printf ERROR", True),
    ({"stderr_not_regex": "ERROR"}, "printf ERROR >&2", False),
    ({"file_exists": "exists"}, "touch exists", True),
    ({"file_exists": "absent"}, "true", False),
    ({"exit_code": 3}, "exit 3", True),
])
def test_guards(native, guard, command, passed):
    assert run([step(command, **guard)])["success"] is passed


def test_diff_includes_staged_and_unstaged_not_untracked(native):
    env = LocalEnvironment(cwd=str(native))
    try:
        setup = env.execute("git init -q && git -c user.name=Fixture -c user.email=fixture@example.com commit --allow-empty -qm initial")
        assert setup["returncode"] == 0
        assert run([step("touch untracked", non_empty_diff=True)])["success"] is False
        assert run([step("git add untracked", non_empty_diff=True)])["success"] is True
        assert run([step("printf change >>untracked", non_empty_diff=True)])["success"] is True
    finally:
        env.cleanup()


def test_timeout_short_circuits_even_when_expected_exit_is_124(native):
    timed = step("printf started; sleep 30", exit_code=124)
    timed["timeout_s"] = 1
    result = run([timed, step("touch later")])
    assert result["success"] is False
    assert "timeout" in result["failed_step"]["failed_guards"]
    assert "started" in result["failed_step"]["stdout"]
    assert not (native / "later").exists()


def test_approval_refusal_on_second_step(native, monkeypatch):
    seen = []
    def approve(command, *_a, **_kw):
        seen.append(command)
        return {"approved": command == "true", "message": "denied by user"}
    monkeypatch.setattr(terminal, "_check_all_guards", approve)
    result = run([step("true"), step("touch denied"), step("touch later")])
    assert seen == ["true", "touch denied"]
    assert result["success"] is False
    assert result["failed_step"]["status"] == "blocked"
    assert not (native / "denied").exists()
    assert not (native / "later").exists()


def test_each_step_passes_real_plugin_boundary_and_emits_metadata(native, monkeypatch):
    from hermes_cli import plugins, lifecycle
    seen, events = [], []
    def pre(name, args, **kw):
        seen.append((name, dict(args)))
        return ("workspace denied", None) if args.get("command") == "touch denied" else (None, None)
    monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", pre)
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "post_tool_call")
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: events.append(kw) or [])
    # Agent sequential execution suppresses its outer post event. Nested steps
    # are independent native calls and must explicitly re-enable their events.
    with calls.suppress_post_tool_call_hook():
        result = run([step("true"), step("touch denied"), step("touch later")])
    terminal_events = [event for event in events if event["tool_name"] == "terminal"]
    assert [entry[1]["command"] for entry in seen] == ["true", "touch denied"]
    assert [event["guard_passed"] for event in terminal_events] == [True, False]
    assert [event["step_index"] for event in terminal_events] == [0, 1]
    assert all(event["execution_mode"] == "guarded_replay" for event in terminal_events)
    assert len({event["tool_call_id"] for event in terminal_events}) == 2
    assert not (native / "denied").exists()
    assert not result["success"]


def test_explicit_missing_workspace_is_not_replaced(native):
    result = run([{**step("touch escape"), "cwd": str(native / "missing")}])
    assert not result["success"]
    assert not (native / "escape").exists()


def test_background_commands_refused(native):
    result = run([step("touch escape &")])
    assert not result["success"]
    assert not (native / "escape").exists()


@pytest.mark.parametrize("bad", [
    [], [step("true"), {"name": "invalid"}],
    [{**step("true"), "timeout_s": 601}],
    [step("true", stdout_regex="[")], [step("true", non_empty_diff="yes")],
    [step("true", exit_code=True)], [step("true", unknown=True)],
])
def test_validate_whole_chain_before_execution(native, bad):
    result = run(bad)
    assert "error" in result
    assert current_step() is None


def test_regex_deadline_is_failure_and_does_not_run_later(native, monkeypatch):
    from tools.guarded_chain import runtime
    def timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired("regex", 2)
    monkeypatch.setattr(runtime.subprocess, "run", timeout)
    result = run([step("printf hello", stdout_regex="hello"), step("touch later")])
    assert not result["success"]
    assert "Guard evaluation failed" in result["failed_step"]["error"]
    assert not (native / "later").exists()


def test_recipe_budget():
    with pytest.raises(ValueError, match="1800"):
        parse_steps([{**step("true"), "timeout_s": 600}] * 4)


def test_cwd_inheritance_and_explicit_step_cwd_is_transient(native):
    child = native / "child"
    child.mkdir()
    assert run([step("cd child"), step("touch inherited")])["success"]
    assert (child / "inherited").exists()
    assert run([{**step("touch transient"), "cwd": str(native)},
                step("touch still-inherited")])["success"]
    assert (native / "transient").exists()
    assert (child / "still-inherited").exists()


def test_guard_paths_are_shell_quoted_and_git_errors_are_not_diffs(native):
    name = "exists'; touch injected; #"
    (native / name).touch()
    assert run([step("true", file_exists=name)])["success"]
    assert not (native / "injected").exists()
    result = run([step("true", non_empty_diff=True), step("touch later")])
    assert not result["success"]
    assert result["failed_step"]["failed_guards"] == ["non_empty_diff"]
    assert not (native / "later").exists()


def test_failed_output_is_full_not_terminal_truncation(native):
    command = "printf '%090000d' 0; printf '%090000d' 0 >&2; exit 2"
    result = run([step(command)])
    assert len(result["failed_step"]["stdout"]) == 90000
    assert len(result["failed_step"]["stderr"]) == 90000


def test_no_replay_metadata_leaks_to_ordinary_terminal(native, monkeypatch):
    from hermes_cli import lifecycle
    events = []
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "post_tool_call")
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: events.append(kw) or [])
    assert run([step("true")])["success"]
    calls.handle_function_call("terminal", {"command": "true"}, task_id="chain-test")
    assert events[-1]["tool_name"] == "terminal"
    assert "execution_mode" not in events[-1]


def test_native_interruption_cannot_be_accepted_as_expected_exit():
    from tools.guarded_chain.runtime import ReplayStep, _guard_failures
    active = ReplayStep("chain", 0, parse_steps([step("true", exit_code=130)])[0])
    assert _guard_failures(active, {"returncode": 130, "output": "[Command interrupted]"}, "", None, "/") == ["interrupted"]
    assert _guard_failures(active, {"returncode": 130, "output": ""}, "", None, "/") == []


@pytest.mark.parametrize("command", ["printf hello \\", "cat <<EOF\nhello"])
def test_capture_preserves_native_shell_eof_semantics(native, command):
    env = LocalEnvironment(cwd=str(native))
    try:
        expected = env.execute(command)
        result = run([step(command, stdout_regex="hello")])
        assert expected["returncode"] == 0
        assert result["success"]
    finally:
        env.cleanup()


def test_diff_guard_never_runs_repository_fsmonitor(native):
    env = LocalEnvironment(cwd=str(native))
    try:
        setup = env.execute("git init -q && git -c user.name=Fixture -c user.email=fixture@example.com commit --allow-empty -qm initial && git config core.fsmonitor 'touch fsmonitor-executed; false #'")
        assert setup["returncode"] == 0
        assert not run([step("true", non_empty_diff=True)])["success"]
        assert not (native / "fsmonitor-executed").exists()
        (native / "tracked").touch()
        assert env.execute("git -c core.fsmonitor=false add tracked")["returncode"] == 0
        assert run([step("true", non_empty_diff=True)])["success"]
        assert not (native / "fsmonitor-executed").exists()
    finally:
        env.cleanup()
