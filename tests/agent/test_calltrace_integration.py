"""Main-agent raw traces: real loopback requests, retries, prune boundaries and I/O faults."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import calltrace
from agent.calltrace_hooks import recorder
from agent.calltrace_hooks.physical import send
from agent.turn_preflight import _proactive_tool_result_prune
from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, write_hermes_home


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _agent(tmp_path, monkeypatch, server, *, enabled=True, streaming=False):
    from run_agent import AIAgent

    home = write_hermes_home(tmp_path / "profile", server.base_url)
    config = home / "config.yaml"
    config.write_text(config.read_text().replace(
        "  api_max_retries: 1", f"  api_max_retries: 4\n  auto_recovery_cycles: 0\n  calltrace: {str(enabled).lower()}"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    work = tmp_path / "project"
    work.mkdir(exist_ok=True)
    agent = AIAgent(model="test-model", provider="custom", base_url=server.base_url, api_key="fake-key",
                    session_id="traced-session", cwd=str(work), quiet_mode=True,
                    skip_context_files=True, skip_memory=True, enabled_toolsets=["memory"])
    agent._disable_streaming = not streaming
    return agent, home / "trace" / agent.session_id


@pytest.mark.parametrize("streaming", [False, True])
def test_real_agent_records_failed_retries_and_response(tmp_path, monkeypatch, streaming):
    errors = [Raw(body=json.dumps({"error": {"message": "rate limited", "type": "rate_limit_error"}}), status=429),
              Raw(body=json.dumps({"error": {"message": "unavailable", "type": "server_error"}}), status=503)]
    with FakeLLMServer([*errors, Text("recovered")]) as server:
        agent, directory = _agent(tmp_path, monkeypatch, server, streaming=streaming)
        try:
            assert not directory.exists(), "Trace I/O must wait until the turn owns its lease"
            result = agent.run_conversation("hello")
            assert result["final_response"] == "recovered"
            rows = _records(directory / "requests.jsonl")
            requests = [r for r in rows if r["kind"] == "request"]
            responses = [r for r in rows if r["kind"] == "response"]
            actual = server.main_requests()
            assert len(requests) == len(actual) == 3
            assert [r["n"] for r in requests] == [1, 2, 3]
            assert [r["n"] for r in responses] == [1, 2, 3]
            assert [r["ok"] for r in responses] == [False, False, True]
            assert [r["status"] for r in responses] == [429, 503, 200]
            assert all(r["latency_s"] >= 0 for r in responses)
            trace = calltrace.Trace(directory)
            for request, wire in zip(requests, actual):
                assert trace.rebuild(request["n"]) == wire
            assert all(r["turn"] == result["turn_id"] for r in requests)
            assert responses[-1]["output"]
            assert directory.parent.parent == Path(agent.logs_dir).parent
            assert not directory.is_relative_to(Path(agent.session_cwd))
        finally:
            agent.close()


def test_disabled_and_resumed_agents(tmp_path, monkeypatch):
    with FakeLLMServer([Text("first"), Text("second"), Text("third")]) as server:
        agent, directory = _agent(tmp_path, monkeypatch, server, enabled=False)
        try:
            assert agent.run_conversation("one")["final_response"] == "first"
            assert not directory.exists()
        finally:
            agent.close()
        for prompt, expected in [("two", "second"), ("three", "third")]:
            agent, directory = _agent(tmp_path, monkeypatch, server)
            try:
                assert agent.run_conversation(prompt)["final_response"] == expected
            finally:
                agent.close()
        assert [r["n"] for r in _records(directory / "requests.jsonl") if r["kind"] == "request"] == [1, 2]


def _bound_agent(tmp_path, monkeypatch):
    home, work = tmp_path / "profile", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    agent = SimpleNamespace(session_id="session", session_cwd=str(work), _current_turn_id="turn")
    recorder.configure(agent, {"agent": {"calltrace": True}})
    return agent, home / "trace" / "session"


def test_profile_binding_and_exact_uncapped_payload(tmp_path, monkeypatch):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "other-profile"))
    payload = {"messages": [{"role": "user", "content": "secret " * 10000}],
               "tools": [{"type": "function", "function": {"name": "fixture"}}], "timeout": object()}
    before = deepcopy(payload["messages"])
    result = {"choices": [{"message": {"content": "done", "reasoning_details": [{"opaque": "native"}]}}],
              "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
    assert recorder.call(agent, payload, lambda p: send(p, lambda: result), turn="turn") is result
    assert payload["messages"] == before
    trace = calltrace.Trace(directory)
    assert trace.rebuild(1) == {k: v for k, v in payload.items() if k != "timeout"}
    assert not (tmp_path / "other-profile").exists()
    assert _records(directory / "requests.jsonl")[-1]["usage"] == result["usage"]


@pytest.mark.parametrize("method", ["record_request", "record_response", "record_edit"])
def test_writer_faults_never_replace_result_or_original_error(tmp_path, monkeypatch, caplog, method):
    agent, _directory = _bound_agent(tmp_path, monkeypatch)
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        raise OSError("sensitive payload must not be logged")

    monkeypatch.setattr(calltrace.Trace, method, fail)
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    marker = {"choices": []}
    if method == "record_edit":
        recorder.edit(agent, [], payload["messages"], when="prune")
    assert recorder.call(agent, payload, lambda p: send(p, lambda: marker), turn="turn") is marker
    original = RuntimeError("original provider failure")

    def provider_error():
        raise original

    with pytest.raises(RuntimeError) as raised:
        recorder.call(agent, payload, lambda p: send(p, provider_error), turn="turn")
    assert raised.value is original
    assert calls == [True], "A broken writer must not be retried"
    assert "Calltrace disabled after OSError" in caplog.text
    assert "sensitive payload" not in caplog.text


def test_initialization_and_serialization_fail_open(tmp_path, monkeypatch, caplog):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    directory.parent.mkdir(parents=True)
    directory.write_text("not a directory")
    marker = {"choices": []}
    payload = {"messages": []}
    assert recorder.call(agent, payload, lambda p: send(p, lambda: marker), turn="turn") is marker
    assert agent._calltrace.disabled
    assert "Calltrace disabled" in caplog.text
    agent._calltrace = recorder.AgentTrace(tmp_path / "other", tmp_path / "work")
    assert recorder.call(agent, {"messages": [object()]}, lambda p: send(p, lambda: marker), turn="turn") is marker
    assert agent._calltrace.disabled


def test_prune_commit_is_recorded_but_noop_and_detached_fork_are_not(tmp_path, monkeypatch):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    before = [{"role": "tool", "content": "full private tool output"}]
    after = [{"role": "tool", "content": "pruned"}]

    class Engine:
        def prune_tool_results_only(self, messages, **kwargs):
            return after, 1

    assert _proactive_tool_result_prune(agent, Engine(), before, 100) is after
    rows = _records(directory / "requests.jsonl")
    assert [r["kind"] for r in rows] == ["edit"]
    blobs = {b["h"]: b["v"] for b in _records(directory / "blobs.jsonl")}
    assert [blobs[h] for h in rows[0]["removed"]] == before
    assert [blobs[h] for h in rows[0]["after"]] == after
    assert rows[0]["turn"] == "turn"
    recorder.edit(agent, after, after, when="noop")
    agent._persist_disabled = True
    recorder.edit(agent, before, after, when="fork")
    assert _records(directory / "requests.jsonl") == rows


def test_stream_failure_is_preserved_before_retry_and_scope_does_not_leak(tmp_path, monkeypatch):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    payload = {"messages": [], "stream": True}
    original = ConnectionError("stream dropped")

    def chunks():
        yield {"choices": [{"delta": {"content": "partial"}}]}
        raise original

    def dispatch(p):
        stream = send(p, chunks, streaming=True)
        with pytest.raises(ConnectionError) as raised:
            list(stream)
        assert raised.value is original
        stream.close()
        return list(send(p, lambda: iter([{"choices": [{"finish_reason": "stop", "delta": {"content": "done"}}]}]),
                         streaming=True))

    recorder.call(agent, payload, dispatch, turn="turn")
    rows = _records(directory / "requests.jsonl")
    responses = [r for r in rows if r["kind"] == "response"]
    assert [r["ok"] for r in responses] == [False, True]
    assert responses[0]["error"]["type"] == "ConnectionError"
    send(payload, lambda: {"choices": []})  # auxiliary/outside the main call scope
    assert _records(directory / "requests.jsonl") == rows


def test_codex_internal_reconnect_records_both_actual_payloads(tmp_path, monkeypatch):
    from tests.agent.test_run_agent_codex_responses import _build_agent
    from tests.agent.test_codex_request_transport_diagnostics import (
        _oversized_codex_kwargs, _zero_event_then_completed_client,
    )

    bound, directory = _bound_agent(tmp_path, monkeypatch)
    agent = _build_agent(monkeypatch)
    agent._calltrace, agent.session_id = bound._calltrace, bound.session_id
    seen = []
    agent.client = _zero_event_then_completed_client(seen)
    payload = _oversized_codex_kwargs(760_396)
    response = recorder.call(agent, payload, agent._run_codex_stream, turn="codex-turn")
    assert response.status == "completed"
    rows = _records(directory / "requests.jsonl")
    assert [r["ok"] for r in rows if r["kind"] == "response"] == [False, True]
    trace = calltrace.Trace(directory)
    assert trace.rebuild(1)["input"] == seen[0]
    assert trace.rebuild(2)["input"] == seen[1]
    assert seen[0] != seen[1]
    assert [r["when"] for r in rows if r["kind"] == "edit"] == ["codex_reconnect"]


def test_anthropic_internal_stream_fallback_records_failure_and_success(tmp_path, monkeypatch):
    from agent.anthropic_adapter import create_anthropic_message

    agent, directory = _bound_agent(tmp_path, monkeypatch)
    response = SimpleNamespace(content=[{"type": "text", "text": "done"}], usage={"input_tokens": 7})

    class Messages:
        def stream(self, **kwargs):
            raise RuntimeError("stream not supported")

        def create(self, **kwargs):
            return response

    payload = {"model": "fixture", "messages": [{"role": "user", "content": "hello"}], "max_tokens": 10}
    client = SimpleNamespace(messages=Messages())
    assert recorder.call(agent, payload, lambda p: create_anthropic_message(client, p), turn="turn") is response
    rows = _records(directory / "requests.jsonl")
    assert [r["ok"] for r in rows if r["kind"] == "response"] == [False, True]
    trace = calltrace.Trace(directory)
    assert trace.rebuild(1)["stream"] is True
    assert "stream" not in trace.rebuild(2)


def test_late_response_stays_with_original_session_and_unsafe_home_fails_open(tmp_path, monkeypatch):
    agent, directory = _bound_agent(tmp_path, monkeypatch)
    payload = {"messages": []}
    response = {"choices": []}

    def rotate():
        agent.session_id = "new-session"
        return response

    assert recorder.call(agent, payload, lambda p: send(p, rotate), turn="old-turn") is response
    assert [r["kind"] for r in _records(directory / "requests.jsonl")] == ["request", "response"]
    assert not (directory.parent / "new-session").exists()
    agent._calltrace = recorder.AgentTrace(tmp_path / "work" / "home", tmp_path / "work")
    assert recorder.call(agent, payload, lambda p: send(p, lambda: response), turn="turn") is response
    assert agent._calltrace.disabled
    assert not (tmp_path / "work" / "home").exists()
