"""Bare-interpreter contract tests; no Hermes imports in the child process."""

import ast
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread

import pytest


RUNNER = Path(__file__).resolve().parents[2] / "agent" / "stdlib_runner.py"


def test_only_stdlib_imports():
    # Deliberate AST contract guard required by the standalone runner's spec.
    tree = ast.parse(RUNNER.read_text(encoding="utf-8"), feature_version=(3, 10))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] in sys.stdlib_module_names for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert node.module.split(".")[0] in sys.stdlib_module_names


def reply(content=None, calls=None, cost=0.01):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message}], "usage": {"cost": cost}}


def bash(command, identifier="bash-1"):
    return {"id": identifier, "type": "function", "function": {
        "name": "bash", "arguments": json.dumps({"command": command})}}


@contextmanager
def provider(responses, received_headers=None):
    requests = []
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                assert self.path == "/v1/chat/completions"
                if received_headers is not None:
                    received_headers.append(dict(self.headers))
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append(json.loads(body) if body else {})
                response = responses[len(requests) - 1]
                if isinstance(response, tuple):
                    status, location = response
                    self.send_response(status)
                    self.send_header("Location", location)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if response == "truncated-http":
                    self.send_header("Content-Length", "10000")
                    self.end_headers()
                    self.wfile.write(b'{"choices":')
                    self.close_connection = True
                    return
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            except (AssertionError, IndexError, json.JSONDecodeError) as exc:
                errors.append(exc)
                self.send_error(500)

        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not errors


def run_session(tmp_path, url, **options):
    config = {"base_url": url, "model": "mock", "max_turns": 5,
              "bash_timeout_seconds": 2.0, "tool_output_max_chars": 120, **options}
    (tmp_path / "config.json").write_text(json.dumps(config))
    (tmp_path / "prompt.md").write_text("Run in a disposable container.")
    (tmp_path / "task.md").write_text("Exercise the bash tool.")
    # -I -S removes site-packages, user site, and PYTHONPATH. The standalone
    # child cannot accidentally rely on this checkout's installed dependencies.
    return subprocess.run(
        [sys.executable, "-I", "-S", str(RUNNER), "--session-dir", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=15, check=False,
    )


def journal(tmp_path):
    return [json.loads(line) for line in (tmp_path / "log/journal.jsonl").read_text().splitlines()]


@pytest.mark.platforms("posix")
def test_mock_loop_spills_truncates_meters_and_finishes(tmp_path):
    output = "HEAD" + "m" * 10000 + "TAIL"
    with provider([reply(calls=[bash("printf '" + output + "'; printf err >&2; pwd > cwd.txt")]),
                   reply("Finished the task.")]) as (url, requests):
        process = run_session(tmp_path, url)
    assert process.returncode == 0, process.stderr
    assert requests[0]["messages"] == [
        {"role": "system", "content": "Run in a disposable container."},
        {"role": "user", "content": "Exercise the bash tool."},
    ]
    assert requests[0]["tools"][0]["function"]["name"] == "bash"
    assert requests[0]["stream"] is False
    messages = requests[1]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool"]
    tool = json.loads(messages[-1]["content"])
    assert tool["exit_code"] == 0
    assert not tool["timed_out"]
    assert tool["truncated"]
    assert tool["output"].startswith("HEAD") and tool["output"].endswith("TAILerr")
    assert len(tool["output"]) == 120
    assert (tmp_path / tool["output_file"]).read_text() == output + "err"
    assert (tmp_path / "cwd.txt").read_text().strip() == str(tmp_path)
    assert (tmp_path / "log/result.md").read_text() == "Finished the task.\n"
    meters = [e for e in journal(tmp_path) if e["event"] == "meter"]
    assert [e["turn"] for e in meters] == [1, 2]
    assert meters[-1]["cost_usd"] == pytest.approx(0.02)
    assert len(process.stdout.splitlines()) == 2
    assert (tmp_path / "log/turns.md").read_text() == process.stdout
    assert journal(tmp_path)[-1]["reason"] == "completed"


@pytest.mark.platforms("posix")
def test_timeout_kills_descendant_not_just_shell(tmp_path):
    # The child keeps running even after its parent shell dies unless killpg is
    # used. Provider's next turn probes it, avoiding a timing-based sleep test.
    command = "sleep 60 & child=$!; echo $child > child.pid; echo ready; wait"
    probe = "pid=$(cat child.pid); ps -o stat= -p \"$pid\" > child.state || true"
    with provider([reply(calls=[bash(command)]), reply(calls=[bash(probe)]),
                   reply("Timeout recovered.")]) as (url, requests):
        process = run_session(tmp_path, url)
    assert process.returncode == 0, process.stderr
    timed = json.loads(requests[1]["messages"][-1]["content"])
    assert timed["timed_out"] and timed["exit_code"] < 0
    assert timed["output"] == "ready\n"
    # A killed orphan may remain a zombie until container PID 1 reaps it.
    assert (tmp_path / "child.state").read_text().strip() in ("", "Z", "Z+")
    assert journal(tmp_path)[-1]["reason"] == "completed"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("options,reason,count", [
    ({"max_turns": 1}, "max_turns", 1),
    ({"max_turns": 0}, "max_turns", 0),
    ({"max_cost_usd": 0}, "max_cost_usd", 0),
    ({"max_cost_usd": 0.005}, "max_cost_usd", 1),
])
def test_limits_stop_without_another_provider_call(tmp_path, options, reason, count):
    with provider([reply(calls=[bash("echo executed > executed.txt")])]) as (url, requests):
        process = run_session(tmp_path, url, **options)
    assert process.returncode == 0, process.stderr
    assert len(requests) == count
    assert journal(tmp_path)[-1]["reason"] == reason
    assert reason in (tmp_path / "log/result.md").read_text()
    assert (tmp_path / "executed.txt").exists() == (reason == "max_turns" and count == 1)


@pytest.mark.platforms("posix")
def test_invalid_tool_is_reported_and_loop_can_recover(tmp_path):
    invalid = bash("echo must-not-run > bad.txt")
    invalid["function"]["name"] = "unknown"
    with provider([reply(calls=[invalid]), reply("Recovered.")]) as (url, requests):
        process = run_session(tmp_path, url)
    assert process.returncode == 0
    assert "only the bash tool" in requests[1]["messages"][-1]["content"]
    assert not (tmp_path / "bad.txt").exists()


@pytest.mark.platforms("posix")
def test_priced_usage_enforces_budget(tmp_path):
    response = reply(calls=[bash("echo not-executed > bad.txt")])
    response["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500}
    with provider([response]) as (url, _requests):
        process = run_session(tmp_path, url, max_cost_usd=0.001,
                              input_cost_per_million=1, output_cost_per_million=2)
    assert process.returncode == 0
    assert not (tmp_path / "bad.txt").exists()
    assert journal(tmp_path)[-1]["cost_usd"] == pytest.approx(0.002)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("response", [
    "truncated-http",
    {"choices": []}, [], {"choices": [{"message": None}]},
    {"choices": [{"message": {"content": ["invalid"]}}]},
    {"choices": [{"message": {"content": {"invalid": True}}}]},
    {"choices": [{"message": {"tool_calls": [None]}}]},
    {"choices": [{"message": {"content": "ok"}}], "usage": []},
])
def test_provider_error_writes_result_and_meter(tmp_path, response):
    with provider([response]) as (url, _requests):
        process = run_session(tmp_path, url)
    assert process.returncode == 1
    assert journal(tmp_path)[-1]["reason"] == "error"
    assert "Stopped: error" in (tmp_path / "log/result.md").read_text()
    assert "meter turn=1" in process.stdout


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("limit", [0, 1, 51, 120])
def test_multiple_tools_preserve_raw_bytes_and_exit_status(tmp_path, limit):
    with provider([reply(calls=[bash("printf '\\377short'; exit 7", "a"),
                                bash("printf second", "b")]), reply()]) as (url, requests):
        process = run_session(tmp_path, url, tool_output_max_chars=limit)
    assert process.returncode == 0, process.stderr
    messages = requests[1]["messages"]
    assert [m["tool_call_id"] for m in messages[-2:]] == ["a", "b"]
    first, second = [json.loads(m["content"]) for m in messages[-2:]]
    assert first["exit_code"] == 7 and second["exit_code"] == 0
    assert not first["timed_out"] and not second["timed_out"]
    assert len(first["output"]) <= limit and len(second["output"]) <= limit
    assert (tmp_path / first["output_file"]).read_bytes() == b"\xffshort"
    assert (tmp_path / second["output_file"]).read_bytes() == b"second"
    if limit >= 51:
        assert first["output"] == "\ufffdshort"
        assert second["output"] == "second"
        assert not first["truncated"] and not second["truncated"]
    assert (tmp_path / "log/result.md").read_text() == "\n"


@pytest.mark.platforms("posix")
def test_repeated_invocation_does_not_overwrite_prior_result(tmp_path):
    with provider([reply("Original.")]) as (url, requests):
        first = run_session(tmp_path, url)
        second = run_session(tmp_path, url)
    assert first.returncode == 0 and second.returncode == 1
    assert len(requests) == 1
    assert (tmp_path / "log/result.md").read_text() == "Original.\n"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_provider_redirect_cannot_forward_credentials(tmp_path, monkeypatch, status):
    credential = "synthetic-redirect-test-secret"
    monkeypatch.setenv("STDLIB_TEST_KEY", credential)
    source_headers, destination_headers = [], []
    with provider([reply("Must not follow.")], destination_headers) as (destination, diverted):
        with provider([(status, destination + "/chat/completions")], source_headers) as (url, requests):
            process = run_session(tmp_path, url, api_key_env="STDLIB_TEST_KEY")
    assert len(requests) == 1
    assert source_headers[0]["Authorization"] == "Bearer " + credential
    assert diverted == [] and destination_headers == []
    assert process.returncode == 1
    assert journal(tmp_path)[-1]["reason"] == "error"
    assert "meter turn=1" in process.stdout
    logs = "".join(path.read_text() for path in (tmp_path / "log").glob("*.*"))
    assert credential not in logs + process.stdout + process.stderr
    assert "Stopped: error" in (tmp_path / "log/result.md").read_text()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("options,usage", [
    ({"max_cost_usd": 10**400}, None),
    ({"input_cost_per_million": 10**400}, None),
    ({"bash_timeout_seconds": 10**400}, None),
    ({}, {"cost": 10**400}),
    ({"input_cost_per_million": 1.0}, {"prompt_tokens": 10**400}),
    ({"output_cost_per_million": 1.0}, {"completion_tokens": 10**400}),
    ({"input_cost_per_million": 1e308}, {"prompt_tokens": 10**308}),
    ({"input_cost_per_million": 1.0}, {"prompt_tokens": -1}),
    ({"input_cost_per_million": 1.0}, {"prompt_tokens": True}),
], ids=["budget", "rate", "timeout", "cost", "input-tokens", "output-tokens",
        "arithmetic", "negative-tokens", "bool-tokens"])
def test_invalid_numeric_inputs_stop_cleanly(tmp_path, options, usage):
    response = reply(calls=[bash("echo must-not-run > bad.txt")])
    if usage is not None:
        response["usage"] = usage
    with provider([response]) as (url, requests):
        process = run_session(tmp_path, url, **options)
    assert process.returncode == 1
    assert "Traceback" not in process.stderr
    assert not (tmp_path / "bad.txt").exists()
    events = journal(tmp_path)
    assert events[-1]["event"] == "stop" and events[-1]["reason"] == "error"
    assert events[-1]["cost_usd"] == 0
    assert any(event["event"] == "error" for event in events)
    assert "Stopped: error" in (tmp_path / "log/result.md").read_text()
    assert len(requests) == (usage is not None)
    assert len(process.stdout.splitlines()) == (usage is not None)


@pytest.mark.platforms("posix")
def test_accumulated_cost_overflow_preserves_finite_last_cost(tmp_path):
    with provider([reply(calls=[bash("printf first > ran.txt")], cost=1e308),
                   reply(calls=[bash("printf second > ran.txt")], cost=1e308)]) as (url, requests):
        process = run_session(tmp_path, url, max_cost_usd=1.7e308)
    assert process.returncode == 1
    assert "Traceback" not in process.stderr
    assert len(requests) == 2
    assert (tmp_path / "ran.txt").read_text() == "first"
    events = journal(tmp_path)
    assert events[-1] == {"event": "stop", "reason": "error", "turns": 2, "cost_usd": 1e308}
    meters = [event for event in events if event["event"] == "meter"]
    assert [event["cost_usd"] for event in meters] == [1e308, 1e308]
    assert len(process.stdout.splitlines()) == 2
    assert "Stopped: error" in (tmp_path / "log/result.md").read_text()
