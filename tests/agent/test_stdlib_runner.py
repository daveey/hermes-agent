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


def bash(command, identifier="bash-1", **options):
    return {"id": identifier, "type": "function", "function": {
        "name": "bash", "arguments": json.dumps({"command": command, **options})}}


@contextmanager
def provider(responses, received_headers=None, endpoint="/v1/chat/completions"):
    requests = []
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                assert self.path == endpoint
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


def native_reply(mode, content=None, calls=(), **usage):
    """Wire fixtures intentionally use each API's native shape, not the adapter."""
    if mode == "responses":
        blocks = [{"type": "reasoning", "id": "rs_1", "summary": [],
                   "encrypted_content": "opaque-state"}] if calls else []
        blocks += [{"type": "function_call", "id": "fc_" + call["id"],
                    "call_id": call["id"], **call["function"]} for call in calls]
        if content is not None:
            blocks.append({"type": "message", "id": "msg_1", "role": "assistant",
                           "content": [{"type": "output_text", "text": content, "annotations": []}]})
        return {"status": "completed", "output": blocks,
                "usage": {"input_tokens": 100, "output_tokens": 10, **usage}}
    blocks = [{"type": "thinking", "thinking": "Plan", "signature": "opaque-signature"}] if calls else []
    blocks += [{"type": "tool_use", "id": call["id"], "name": call["function"]["name"],
                "input": json.loads(call["function"]["arguments"])} for call in calls]
    if content is not None:
        blocks.append({"type": "text", "text": content})
    return {"type": "message", "role": "assistant", "content": blocks,
            "stop_reason": "tool_use" if calls else "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 10, **usage}}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mode,endpoint", [("responses", "/v1/responses"),
                                          ("anthropic_messages", "/v1/messages")])
def test_native_provider_loop_replays_history_and_meters(tmp_path, monkeypatch, mode, endpoint):
    monkeypatch.setenv("STDLIB_TEST_KEY", "synthetic-native-test-secret")
    headers = []
    output = "HEAD" + "x" * 1000 + "TAIL"
    calls = [bash("printf '" + output + "'", "first", timeout_s=1, description="Print long output"),
             bash("printf second > second.txt", "second")]
    first = native_reply(mode, calls=calls)
    with provider([first, native_reply(mode, "Native complete.")], headers, endpoint) as (url, requests):
        process = run_session(tmp_path, url, api_mode=mode, api_key_env="STDLIB_TEST_KEY",
                              input_cost_per_million=1, output_cost_per_million=2)
    assert process.returncode == 0, process.stderr
    assert len(requests) == 2
    assert (tmp_path / "second.txt").read_text() == "second"
    assert (tmp_path / "log/result.md").read_text() == "Native complete.\n"
    initial, followup = requests
    if mode == "responses":
        assert initial["instructions"] == "Run in a disposable container."
        assert initial["input"] == [{"role": "user", "content": "Exercise the bash tool."}]
        assert initial["store"] is False
        assert initial["include"] == ["reasoning.encrypted_content"]
        assert initial["max_output_tokens"] == 4096
        assert initial["tools"][0]["name"] == "bash"
        assert initial["tools"][0]["strict"] is False
        assert followup["input"][1:4] == first["output"]
        results = followup["input"][-2:]
        assert [item["call_id"] for item in results] == ["first", "second"]
        assert all(item["type"] == "function_call_output" for item in results)
        tools = [json.loads(item["output"]) for item in results]
        assert headers[0]["Authorization"] == "Bearer synthetic-native-test-secret"
    else:
        assert initial["system"] == "Run in a disposable container."
        assert initial["messages"] == [{"role": "user", "content": "Exercise the bash tool."}]
        assert initial["max_tokens"] == 4096
        assert initial["tools"][0]["name"] == "bash"
        assert followup["messages"][1] == {"role": "assistant", "content": first["content"]}
        assert [item["role"] for item in followup["messages"]] == ["user", "assistant", "user"]
        results = followup["messages"][-1]["content"]
        assert [item["tool_use_id"] for item in results] == ["first", "second"]
        assert all(item["type"] == "tool_result" for item in results)
        tools = [json.loads(item["content"]) for item in results]
        assert headers[0]["X-Api-Key"] == "synthetic-native-test-secret"
        assert headers[0]["Anthropic-Version"] == "2023-06-01"
        assert "Authorization" not in headers[0]
    assert tools[0]["truncated"] and len(tools[0]["output"]) == 120
    assert tools[0]["output"].startswith("HEAD") and tools[0]["output"].endswith("TAIL")
    assert (tmp_path / tools[0]["output_file"]).read_text() == output
    assert tools[1]["exit_code"] == 0
    meters = [event for event in journal(tmp_path) if event["event"] == "meter"]
    assert [event["turn"] for event in meters] == [1, 2]
    assert meters[-1]["cost_usd"] == pytest.approx(0.00024)
    assert (tmp_path / "log/turns.md").read_text() == process.stdout
    assert journal(tmp_path)[-1]["reason"] == "completed"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mode,endpoint", [("responses", "/v1/responses"),
                                          ("anthropic_messages", "/v1/messages")])
def test_native_budget_stops_before_bash(tmp_path, mode, endpoint):
    response = native_reply(mode, calls=[bash("touch forbidden")], input_tokens=1000)
    if mode == "anthropic_messages":
        response["usage"].update(cache_creation_input_tokens=100, cache_read_input_tokens=200)
    with provider([response], endpoint=endpoint) as (url, requests):
        process = run_session(tmp_path, url, api_mode=mode, max_cost_usd=0.0005,
                              input_cost_per_million=1)
    assert process.returncode == 0, process.stderr
    assert len(requests) == 1
    assert not (tmp_path / "forbidden").exists()
    assert journal(tmp_path)[-1]["reason"] == "max_cost_usd"
    expected = 0.001 if mode == "responses" else 0.0013
    assert journal(tmp_path)[-1]["cost_usd"] == pytest.approx(expected)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mode,endpoint,response", [
    ("responses", "/v1/responses", {"status": "incomplete", "output": []}),
    ("responses", "/v1/responses", {"status": "failed", "error": {"message": "failure"}}),
    ("responses", "/v1/responses", {"status": "completed", "output": [None]}),
    ("responses", "/v1/responses", {"status": "completed", "output": "bad"}),
    ("anthropic_messages", "/v1/messages", {"type": "error", "error": {"message": "failure"}}),
    ("anthropic_messages", "/v1/messages", {"stop_reason": "max_tokens", "content": []}),
    ("anthropic_messages", "/v1/messages", {"stop_reason": "end_turn", "content": [None]}),
])
def test_native_errors_do_not_report_success(tmp_path, mode, endpoint, response):
    with provider([response], endpoint=endpoint) as (url, _requests):
        process = run_session(tmp_path, url, api_mode=mode)
    assert process.returncode == 1
    assert "Traceback" not in process.stderr
    assert journal(tmp_path)[-1]["reason"] == "error"
    assert "Stopped: error" in (tmp_path / "log/result.md").read_text()
    assert len(process.stdout.splitlines()) == 1


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("timeout_s", [0.1, 1000])
def test_tool_timeout_override_is_honored_and_capped(tmp_path, timeout_s):
    call = bash("sleep 60 & echo $! > child.pid; echo ready; wait",
                timeout_s=timeout_s, description="Exercise timeout")
    with provider([reply(calls=[call]), reply("Recovered.")]) as (url, requests):
        process = run_session(tmp_path, url, bash_timeout_seconds=0.5)
    assert process.returncode == 0, process.stderr
    result = json.loads(requests[1]["messages"][-1]["content"])
    assert result["timed_out"] and result["exit_code"] < 0
    assert result["output"] == "ready\n"
    assert result["elapsed_seconds"] < 5  # generous bound; never wait for the model's 1000s
    assert (tmp_path / "log/result.md").read_text() == "Recovered.\n"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("arguments", [{"timeout_s": 0}, {"timeout_s": -1},
                                     {"timeout_s": True}, {"timeout_s": "1"},
                                     {"timeout_s": float("inf")}, {"timeout_s": 10**400},
                                     {"description": None}, {"unknown": 1}])
def test_invalid_tool_options_recover_without_execution(tmp_path, arguments):
    with provider([reply(calls=[bash("touch forbidden", **arguments)]), reply("Recovered.")]) as (url, requests):
        process = run_session(tmp_path, url)
    assert process.returncode == 0, process.stderr
    assert not (tmp_path / "forbidden").exists()
    assert "error" in json.loads(requests[1]["messages"][-1]["content"])
    assert journal(tmp_path)[-1]["reason"] == "completed"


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
