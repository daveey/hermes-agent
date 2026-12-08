"""Native foreground execution; internal capture is applied only AFTER terminal safety checks."""

import json
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agent.redact import redact_terminal_output
from terminal_backends.local import build_subprocess_env
from tools.guarded_chain.models import Step
from utils.text import strip_ansi


@dataclass
class ReplayStep:
    chain_id: str
    step_index: int
    step: Step
    guard_passed: bool = False

    def certificate(self) -> dict:
        return {"execution_mode": "guarded_replay", "chain_id": self.chain_id,
                "step_index": self.step_index, "guard_passed": self.guard_passed}


_current: ContextVar[ReplayStep | None] = ContextVar("guarded_chain_step", default=None)


def current_step() -> ReplayStep | None:
    return _current.get()


def replay_metadata() -> dict:
    active = current_step()
    return active.certificate() if active is not None else {}


@contextmanager
def bind_step(active: ReplayStep):
    token = _current.set(active)
    try:
        yield
    finally:
        _current.reset(token)


def _matches(pattern: str, text: str) -> bool:
    # A regex supplied by the model must not monopolize the gateway's GIL. The
    # disposable interpreter has no children and subprocess.run kills it on timeout.
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c",
         "import json,re,sys; p,s=json.load(sys.stdin); print(int(re.search(p,s) is not None))"],
        input=json.dumps([pattern, text]), capture_output=True, text=True,
        timeout=2, check=True, env=build_subprocess_env(),
    )
    return result.stdout.strip() == "1"


def _probe(env, command: str, cwd: str) -> dict:
    return env.execute(command, cwd=cwd, timeout=10, allow_cwd_fallback=False)


def _guard_failures(active: ReplayStep, raw: dict, stderr: str, env, cwd: str) -> list[str]:
    guard = active.step.guard
    failures = []
    if raw.get("hermes_timed_out") or raw.get("returncode") == 124:
        failures.append("timeout")
    if raw.get("returncode") == 130 and "[Command interrupted]" in raw.get("output", ""):
        failures.append("interrupted")
    if raw.get("returncode") != guard.exit_code:
        failures.append("exit_code")
    if guard.stdout_regex is not None and not _matches(guard.stdout_regex, raw.get("output", "")):
        failures.append("stdout_regex")
    if guard.stderr_not_regex is not None and _matches(guard.stderr_not_regex, stderr):
        failures.append("stderr_not_regex")
    if guard.file_exists is not None:
        probe = _probe(env, "test -e " + shlex.quote(guard.file_exists), cwd)
        if probe.get("returncode") != 0:
            failures.append("file_exists")
    if guard.non_empty_diff:
        # HEAD comparison includes staged and unstaged tracked edits, never
        # external diff/textconv/fsmonitor helpers. Repository configuration
        # must not turn a read-only guard into unapproved command execution.
        # Git errors are NOT evidence of a diff.
        probe = _probe(env, "git -c core.fsmonitor=false --no-pager diff --no-ext-diff --no-textconv --quiet HEAD --", cwd)
        if probe.get("returncode") != 1 or probe.get("hermes_timed_out"):
            failures.append("non_empty_diff")
    return failures


def execute_step(active: ReplayStep, command: str, env, *, cwd: str, timeout: int) -> dict:
    """Keep stdout/stderr distinct without replacing the native shell/backend.

    The generated redirection is not model input. The original command has
    already passed terminal's policy, workspace and approval checks unchanged.
    Guard probes run in the declared step cwd, not a cwd the command later enters.
    """
    temp = _probe(env, 'mktemp "${TMPDIR:-/tmp}/hermes-guarded.XXXXXXXXXX"', cwd)
    path = temp.get("output", "").strip()
    if temp.get("returncode") != 0 or not re.fullmatch(r"/[^\r\n\0]+/hermes-guarded\.[A-Za-z0-9]+", path):
        return {"error": "Unable to create backend stderr capture; command did not run", "exit_code": -1}
    quoted = shlex.quote(path)
    raw: dict = {}
    stderr = ""
    try:
        # No retry and no yield-to-background: a guard needs a completed exit
        # status; uncertain native results must never re-run a mutating command.
        # Eval preserves the native EOF boundary (trailing backslash/heredoc)
        # and same-shell cd/export state; braces would change valid commands.
        raw = env.execute("builtin eval -- " + shlex.quote(command) + " 2>" + quoted, cwd=cwd, timeout=timeout,
                          bounded_capture=False, allow_cwd_fallback=False,
                          rewrite_compound_background=False)
        captured = _probe(env, "cat -- " + quoted, "/")
        stderr = captured.get("output", "")
        failures = _guard_failures(active, raw, stderr, env, cwd)
        if captured.get("returncode") != 0 or captured.get("hermes_timed_out"):
            failures.append("stderr_capture")
        active.guard_passed = not failures
        stdout = redact_terminal_output(strip_ansi(raw.get("output", "")), command)
        stderr = redact_terminal_output(strip_ansi(stderr), command)
        return {"output": stdout + stderr, "stdout": stdout, "stderr": stderr,
                "exit_code": raw.get("returncode"), "error": None,
                "failed_guards": failures, "cwd": raw.get("cwd"),
                "cwd_observed": raw.get("cwd_observed", False), **active.certificate()}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"error": f"Guard evaluation failed: {type(exc).__name__}: {exc}",
                "exit_code": raw.get("returncode"),
                "stdout": redact_terminal_output(strip_ansi(raw.get("output", "")), command),
                "stderr": redact_terminal_output(strip_ansi(stderr), command),
                **active.certificate()}
    finally:
        _probe(env, "rm -f -- " + quoted, "/")
