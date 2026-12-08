"""Silence budgets and request-local interactive progress reminders."""

from copy import deepcopy
from functools import wraps
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.progress_reminder import (
    ProgressReminder, add_request_note, begin_turn, enabled_for_agent, observe_response,
)


@pytest.fixture
def clock():
    return Mock(return_value=0.0)


def test_response_threshold_and_rearming(clock):
    reminder = ProgressReminder(clock=clock)
    for _ in range(4):
        reminder.observe("  ")
        assert reminder.note() is None
    reminder.observe("")
    clock.return_value = 10.0
    assert reminder.note().startswith("[harness]")
    assert (reminder.silent, reminder.sent, reminder.since) == (0, 1, 10.0)
    assert reminder.note() is None
    reminder.observe("")
    clock.return_value = 69.999
    assert reminder.note() is None
    clock.return_value = 70.0
    assert reminder.note() is not None
    assert (reminder.silent, reminder.sent, reminder.since) == (0, 2, 70.0)


def test_elapsed_time_needs_a_silent_response(clock):
    reminder = ProgressReminder(clock=clock)
    clock.return_value = 1000.0
    assert reminder.note() is None
    reminder.observe("")
    assert reminder.note() is not None
    assert reminder.note() is None


def test_cap_and_visible_text_reset(clock):
    reminder = ProgressReminder(clock=clock, silent_responses=1)
    for _ in range(3):
        reminder.observe("")
        assert reminder.note() is not None
    for _ in range(5):
        reminder.observe(" ")
        clock.return_value += 100.0
        assert reminder.note() is None
    reminder.observe("I found the cause.")
    assert (reminder.silent, reminder.sent, reminder.since) == (0, 0, clock())
    reminder.observe("")
    assert reminder.note() is not None


def test_custom_thresholds(clock):
    reminder = ProgressReminder(clock=clock, silent_responses=2, silent_seconds=7, max_reminders=1)
    reminder.observe("")
    clock.return_value = 6.999
    assert reminder.note() is None
    clock.return_value = 7
    assert reminder.note() is not None
    reminder.observe("")
    reminder.observe("")
    assert reminder.note() is None
    reminder.reset()
    reminder.observe("")
    reminder.observe("")
    assert reminder.note() is not None


@pytest.fixture
def interactive_env(monkeypatch):
    for name in ("HERMES_KANBAN_TASK", "HERMES_CONTROL_PLANE_CARD_ID", "HERMES_SINGLE_QUERY_SESSION",
                 "HERMES_SESSION_SOURCE", "HERMES_SESSION_SOURCE_EXPLICIT"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("platform, expected", [
    ("cli", True), ("desktop", True), ("tui", True), (None, False),
    ("cron", False), ("api_server", False), ("worker", False),
])
def test_interactive_defaults(interactive_env, platform, expected):
    agent = SimpleNamespace(platform=platform)
    assert enabled_for_agent(agent, None) is expected
    assert enabled_for_agent(agent, False) is False


@pytest.mark.parametrize("key", ["HERMES_KANBAN_TASK", "HERMES_CONTROL_PLANE_CARD_ID"])
def test_workers_cannot_opt_in(interactive_env, monkeypatch, key):
    monkeypatch.setenv(key, "task-123")
    agent = SimpleNamespace(platform="cli")
    assert enabled_for_agent(agent, None) is False
    assert enabled_for_agent(agent, True) is False


@pytest.mark.parametrize("attrs", [{"side_agent": True}, {"_delegate_depth": 1}, {"_oneshot_session": True}])
def test_child_and_oneshot_exclusion(interactive_env, attrs):
    assert enabled_for_agent(SimpleNamespace(platform="cli", **attrs), True) is False


def test_gateway_finite_admission_and_cached_agent(interactive_env):
    from gateway.session_finite import finite_turn_scope

    agent = SimpleNamespace(platform="cli")
    begin_turn(agent)
    assert agent.progress_reminders is True
    with finite_turn_scope(True):
        begin_turn(agent)
        assert agent.progress_reminders is False
        assert agent._progress_reminder is None
    begin_turn(agent)
    assert agent.progress_reminders is True


def test_legacy_oneshot_marker(interactive_env, monkeypatch):
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    assert enabled_for_agent(SimpleNamespace(platform="cli"), None) is False


def test_new_user_message_resets_budget_and_pending_note(interactive_env, clock):
    agent = SimpleNamespace(platform="cli", _progress_reminder=ProgressReminder(clock=clock))
    begin_turn(agent)
    agent._progress_reminder.observe("")
    agent._progress_reminder.sent = 3
    agent._progress_reminder_note = "old note"
    clock.return_value = 30
    begin_turn(agent)
    assert (agent._progress_reminder.silent, agent._progress_reminder.sent, agent._progress_reminder.since) == (0, 0, 30)
    assert agent._progress_reminder_note is None


@pytest.mark.parametrize("text", [None, " ", "<think>hidden</think>", "<thinking>unfinished",
                                       "<REASONING_SCRATCHPAD>hidden</REASONING_SCRATCHPAD>"])
def test_reasoning_is_not_progress(clock, text):
    from agent.agent_runtime_helpers import strip_think_blocks

    reminder = ProgressReminder(clock=clock)
    agent = SimpleNamespace(_progress_reminder=reminder, _strip_think_blocks=lambda s: strip_think_blocks(None, s))
    observe_response(agent, text)
    assert reminder.silent == 1
    observe_response(agent, "<think>hidden</think>Found a failing test.")
    assert reminder.silent == 0
    assert reminder.sent == 0


@pytest.mark.parametrize("parts", [False, True])
def test_request_tail_is_copy_only_and_stable_on_rebuild(clock, parts):
    reminder = ProgressReminder(clock=clock, silent_responses=1)
    agent = SimpleNamespace(_progress_reminder=reminder)
    reminder.observe("")
    content = [{"type": "text", "text": "result"}] if parts else "result"
    history = [{"role": "system", "content": "fixed"}, {"role": "tool", "content": content}]
    before = deepcopy(history)
    first = deepcopy(history)
    suffix = add_request_note(agent, first)
    second = deepcopy(history)
    assert add_request_note(agent, second) == suffix
    assert first == second
    assert history == before
    assert first[:-1] == before[:-1]
    assert "[harness]" in json.dumps(first[-1])
    assert reminder.sent == 1


def test_missing_or_assistant_tail_does_not_consume_budget(clock):
    reminder = ProgressReminder(clock=clock, silent_responses=1)
    agent = SimpleNamespace(_progress_reminder=reminder)
    reminder.observe("")
    for messages in ([], [{"role": "assistant", "content": ""}]):
        assert add_request_note(agent, messages) == ""
    assert reminder.sent == 0
    assert add_request_note(SimpleNamespace(), [{"role": "user", "content": "hello"}]) == ""

@pytest.mark.parametrize("mode", ["interactive", "disabled", "headless", "worker"])
def test_turn_loop_piggybacks_only_interactive_requests(tmp_path, monkeypatch, interactive_env, mode):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import agent.conversation_loop as loop
    from persistence_assembly import open_persistence, profile_scope
    from run_agent import AIAgent
    from tests.fixtures.storage_read import transcript_rows

    (tmp_path / "config.yaml").write_text(
        "model:\n  context_length: 128000\nauxiliary:\n  title_generation:\n    enabled: false\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    if mode == "worker":
        monkeypatch.setenv("HERMES_KANBAN_TASK", "task-progress-test")
    requests = []
    rebuilds = []
    real_assemble = loop.assemble_api_request

    @wraps(real_assemble)
    def assemble(agent, **kwargs):
        history = deepcopy(kwargs["messages"])
        request = real_assemble(agent, **kwargs)
        if getattr(agent, "_progress_reminder_note", None):
            assert real_assemble(agent, **kwargs).api_messages == request.api_messages
            assert kwargs["messages"] == history
            rebuilds.append(request.api_messages)
        return request

    monkeypatch.setattr(loop, "assemble_api_request", assemble)

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request["messages"])
            call = len(requests)
            message = {"role": "assistant", "content": "Done."}
            finish = "stop"
            if call <= 6:
                message.update(content="<think>internal only</think>" if call == 2 else None,
                               reasoning_content="internal reasoning",
                               tool_calls=[{"id": f"lookup-{call}", "type": "function", "function": {
                                   "name": "lookup", "arguments": "{}"}}])
                finish = "tool_calls"
            body = json.dumps({
                "id": "progress-test", "model": "test-model", "created": 0,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        agent = AIAgent(
            model="test-model", provider="openai-compat", api_key="test-key",
            base_url=f"http://127.0.0.1:{server.server_port}/v1", enabled_toolsets=[],
            platform=None if mode == "headless" else "cli",
            progress_reminders=False if mode == "disabled" else None,
            quiet_mode=True, skip_context_files=True, skip_memory=True,
            save_trajectories=False, max_iterations=10,
        )
        agent._disable_streaming = True
        agent._use_prompt_caching = False
        agent.compression_enabled = False
        agent.session_id = "progress-test"
        agent._session_db = agent.persistence = open_persistence(profile_scope(home=tmp_path))
        agent.tools = [{"type": "function", "function": {
            "name": "lookup", "description": "Look up a number",
            "parameters": {"type": "object", "properties": {}},
        }}]
        agent.valid_tool_names = {"lookup"}
        monkeypatch.setattr("tools.calls.handle_function_call", lambda *a, **kw: "Visible tool output is not assistant progress.")
        try:
            result = agent.run_conversation("Look up the answer.")
            assert result["final_response"] == "Done."
            # The independent worker settlement gate adds two stop-loop nudges.
            first_turn_calls = 9 if mode == "worker" else 7
            assert len(requests) == first_turn_calls
            hinted = [i for i, request in enumerate(requests) if "[harness] Give the user" in json.dumps(request)]
            assert hinted == ([5] if mode == "interactive" else [])
            assert len(rebuilds) == (1 if mode == "interactive" else 0)
            for index, history in enumerate((result["messages"], transcript_rows(agent._session_db, agent.session_id))):
                assert "[harness] Give the user" not in json.dumps(history, default=str)
                expected_users = 3 if mode == "worker" and index == 0 else 1
                assert sum(row["role"] == "user" for row in history) == expected_users
            if mode == "worker":
                return  # worker stop scaffolding is deliberately absent from durable history
            if mode == "interactive":
                # Force abandoned state: admission of the next user message must reset it.
                agent._progress_reminder.silent = 5
                agent._progress_reminder.sent = 3
                agent._progress_reminder_note = "[harness] stale"
            agent.run_conversation("Next question", conversation_history=result["messages"])
            assert len(requests) == first_turn_calls + 1
            assert "[harness] stale" not in json.dumps(requests[-1])
            assert "[harness] Give the user" not in json.dumps(requests[-1])
        finally:
            agent.client.close()
            agent._session_db.close()
            server.shutdown()
            thread.join(timeout=5)
