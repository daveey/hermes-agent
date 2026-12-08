"""Composed provider/tool/persistence proofs for model-directed context compression."""

from copy import deepcopy
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_pruning.runtime import ContextPruneRuntime
from agent.tool_dispatch_helpers import _plan_tool_batch_segments
from persistence.conversation.messages import ConversationRequest, TranscriptRead, TranscriptView
from run_agent import AIAgent
from tests.fixtures.storage_read import conversation, transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures import storage_handles
from tools.context_prune_tool import CONTEXT_PRUNE_SCHEMA

close_storage_handles = storage_handles.close_storage_handles


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    with patch("agent.process_bootstrap.OpenAI"), patch("agent.model_metadata.fetch_model_metadata", return_value={}):
        value = AIAgent(
            api_key="test-key", base_url="https://example.com/v1", provider="custom", model="test/model",
            quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["context_prune"],
        )
    value.client = MagicMock()
    value._cached_system_prompt = "Fixed system instructions"
    value._use_prompt_caching = False
    value._disable_streaming = True
    value.compression_enabled = False
    value.save_trajectories = False
    value.tools = [{"type": "function", "function": CONTEXT_PRUNE_SCHEMA}]
    value.valid_tool_names = {"context_prune"}
    value._cleanup_task_resources = MagicMock()
    yield value
    value.close()


def response(action=None, ranges=None, *, usage=None, text="done", call_id="prune-call"):
    calls = None
    if action:
        args = {"action": action}
        if ranges is not None:
            args["ranges"] = ranges
        calls = [SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(
            name="context_prune", arguments=json.dumps(args)))]
        text = ""
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls),
                                 finish_reason="tool_calls" if calls else "stop")],
        model="test/model", usage=usage,
    )


def old_history():
    return [
        {"role": "user", "content": "initial task"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "stale subtask"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "old", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "old", "content": "stale-result-canary " * 1000},
        {"role": "assistant", "content": "subtask complete"},
    ]


def attach_store(agent, tmp_path):
    store = storage_handles.storage_handle(tmp_path / "stored")
    seed_session(store, "prune-session", "cli", model="test/model")
    seed_messages(store, "prune-session", *old_history())
    agent._session_db = agent.persistence = store
    agent._session_db_created = True
    agent.session_id = "prune-session"
    agent._last_flushed_db_idx = 0
    agent._flushed_db_message_ids = set()
    agent._flushed_db_message_session_id = None
    agent._persist_disabled = False
    return store


def usage():
    return SimpleNamespace(prompt_tokens=1000, completion_tokens=12, total_tokens=1012,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=250))


def telemetry(caplog):
    return [json.loads(r.message.split("self prune telemetry: ", 1)[1]) for r in caplog.records
            if "self prune telemetry: " in r.message]


def test_live_loop_inspects_prunes_commits_and_preserves_full_trace(agent, tmp_path, caplog):
    store = attach_store(agent, tmp_path)
    history = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    replies = iter([
        response("inspect", call_id="inspect-call"),
        response("prune", [{"start": 1, "end": 6, "summary": "completed old work"}]),
        response(usage=usage()),
    ])
    requests, durable_at_validation = [], []

    def provider(**kwargs):
        requests.append(deepcopy(kwargs))
        if len(requests) == 3:
            durable_at_validation.extend(conversation(store, agent.session_id))
        return next(replies)

    agent.client.chat.completions.create.side_effect = provider
    with caplog.at_level(logging.INFO):
        result = agent.run_conversation("continue current task", conversation_history=history)
    assert result["final_response"] == "done"
    assert len(requests) == 3
    assert "stale-result-canary " * 10 not in json.dumps(requests[-1])
    assert "stale-result-canary" in json.dumps(durable_at_validation)
    assert any(m.get("tool_call_id") == "prune-call" for m in durable_at_validation)
    active = conversation(store, agent.session_id)
    full = transcript_rows(store, agent.session_id, TranscriptRead(view=TranscriptView.ALL))
    assert "stale-result-canary " * 10 not in json.dumps(active)
    assert "stale-result-canary" in json.dumps(full)
    assert "completed old work" in json.dumps(active)
    assert sum(m.get("tool_call_id") == "prune-call" for m in active) == 1
    record = telemetry(caplog)[-1]
    assert record["outcome"] == "accepted"
    assert record["tokens_reclaimed"] > 0
    assert record["post_prune_cache_hit_ratio"] == 0.25
    assert "stale-result-canary " * 10 not in json.dumps(record)
    assert "completed old work" not in json.dumps(record)
    assert not agent._context_prune.pending
    # A second turn reloaded from the store must not resurrect old context.
    agent.client.chat.completions.create.side_effect = lambda **kw: response(text="next")
    assert agent.run_conversation("next task", conversation_history=active)["final_response"] == "next"
    assert "stale-result-canary " * 10 not in json.dumps(conversation(store, agent.session_id))


class HistoryError(Exception):
    def __init__(self, code):
        super().__init__("unpaired tool call/output")
        self.status_code = code


@pytest.mark.parametrize("error", [HistoryError(400), HistoryError(422), ValueError("unpaired tool call in stream")])
def test_live_loop_rebuilds_after_rejection_without_reexecuting_tools(agent, tmp_path, error, caplog):
    store = attach_store(agent, tmp_path)
    history = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    requests = []

    def provider(**kwargs):
        requests.append(deepcopy(kwargs))
        if len(requests) == 1:
            return response("prune", [{"start": 1, "end": 6}])
        if len(requests) == 2:
            raise error
        return response(usage=usage())

    agent.client.chat.completions.create.side_effect = provider
    with caplog.at_level(logging.INFO):
        result = agent.run_conversation("continue current task", conversation_history=history)
    assert result["final_response"] == "done"
    assert len(requests) == 3
    assert "stale-result-canary " * 10 not in json.dumps(requests[1])
    assert "stale-result-canary" in json.dumps(requests[2])
    assert "[harness] Context prune rolled back" in json.dumps(requests[2])
    assert sum(m.get("tool_call_id") == "prune-call" for m in requests[2]["messages"]) == 1
    assert "stale-result-canary" in json.dumps(conversation(store, agent.session_id))
    assert telemetry(caplog)[-1]["outcome"] == "rolled_back"
    assert telemetry(caplog)[-1]["tokens_reclaimed"] == 0
    assert not agent._context_prune.pending


@pytest.mark.parametrize("with_sidecar", [False, True])
def test_repeated_prompt_rollback_preserves_current_turn_and_persistence_override(agent, tmp_path, with_sidecar):
    store = attach_store(agent, tmp_path)
    history = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    # The current prompt repeats the protected historical initial task verbatim.
    prompt = history[0]["content"]
    original = deepcopy(history[0])
    requests = []
    bind_turn = agent._context_prune.bind_turn

    def bind_with_sidecar(messages, start):
        bind_turn(messages, start)
        if with_sidecar:
            agent._context_prune.turn_user["api_content"] = "CURRENT API VIEW"

    agent._context_prune.bind_turn = bind_with_sidecar

    def provider(**kwargs):
        requests.append(deepcopy(kwargs))
        if len(requests) == 1:
            return response("prune", [{"start": 1, "end": 6}])
        if len(requests) == 2:
            raise HistoryError(422)
        return response()

    agent.client.chat.completions.create.side_effect = provider
    result = agent.run_conversation(
        prompt, conversation_history=history,
        persist_user_message="CLEAN CURRENT", persist_user_timestamp=12345,
    )
    assert result["final_response"] == "done"
    assert result["current_turn_user_idx"] == 6
    assert agent._persist_user_message_idx == 6
    assert result["messages"][0] == original
    current = result["messages"][6]
    assert current["content"] == "CLEAN CURRENT"
    assert current["timestamp"] == 12345
    assert "[harness] Context prune rolled back" in json.dumps(requests[-1]["messages"])
    if with_sidecar:
        assert "CURRENT API VIEW" in json.dumps(requests[-1]["messages"])
    persisted = conversation(store, agent.session_id)
    assert persisted[0]["content"] == original["content"]
    assert persisted[6]["content"] == "CLEAN CURRENT"
    agent.client.chat.completions.create.side_effect = lambda **kw: response(text="next")
    next_result = agent.run_conversation("next task", conversation_history=result["messages"])
    assert next_result["current_turn_user_idx"] == len(result["messages"])
    assert next_result["messages"][6]["content"] == "CLEAN CURRENT"


def test_prune_is_a_batch_barrier_even_inside_deferred_bridge():
    direct = response("inspect").choices[0].message.tool_calls[0]
    reader = SimpleNamespace(id="r", function=SimpleNamespace(name="web_search", arguments='{"query":"x"}'))
    assert [kind for kind, _ in _plan_tool_batch_segments([reader, direct, reader])] == ["sequential"]
    direct.function.name = "tool_call"
    direct.function.arguments = json.dumps({"calls": [{"name": "context_prune", "arguments": {"action": "inspect"}}]})
    assert [kind for kind, _ in _plan_tool_batch_segments([reader, direct, reader])] == ["sequential"]


def test_pending_source_keeps_tail_and_cancel_restores_originals(agent):
    messages = old_history() + [{"role": "user", "content": "current"}]
    state = ContextPruneRuntime()
    state.bind_turn(messages, 6)
    original = deepcopy(messages)
    result = json.loads(state.tool(agent, {"action": "prune", "ranges": [{"start": 1, "end": 6}]}, messages))
    assert "error" not in result
    messages.append({"role": "tool", "tool_call_id": "prune-call", "content": "result"})
    assert state.persistence_messages(messages) == original + messages[-1:]
    state.cancel(agent, messages)
    assert messages == original + [{"role": "tool", "tool_call_id": "prune-call", "content": "result"}]
    assert not state.pending

@pytest.mark.parametrize("terminal", [403, "flush_failed", "interrupt"])
def test_every_exit_resolves_pending_and_next_turn_has_new_owner(agent, tmp_path, terminal):
    store = attach_store(agent, tmp_path)
    history = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    attempts = []
    original_flush = agent._flush_messages_to_session_db

    def provider(**kwargs):
        attempts.append(deepcopy(kwargs))
        if len(attempts) == 1:
            return response("prune", [{"start": 1, "end": 6}])
        if terminal == "flush_failed":
            agent._flush_messages_to_session_db = lambda *a, **k: False
            return response()
        if terminal == "interrupt":
            raise InterruptedError("stopped")
        error = RuntimeError("forbidden")
        error.status_code = terminal
        raise error

    agent.client.chat.completions.create.side_effect = provider
    result = agent.run_conversation("current task", conversation_history=history)
    assert not agent._context_prune.pending
    assert "stale-result-canary " * 10 in json.dumps(result["messages"])
    agent._flush_messages_to_session_db = original_flush
    agent.client.chat.completions.create.side_effect = lambda **kw: response(text="fresh")
    assert agent.run_conversation("new task", conversation_history=result["messages"])["final_response"] == "fresh"
    assert not agent._context_prune.pending


def test_rollback_note_uses_the_appended_steer_sidecar(agent):
    messages = old_history() + [{"role": "user", "content": "current", "api_content": "CURRENT"}]
    state = ContextPruneRuntime()
    state.bind_turn(messages, 6)
    state.tool(agent, {"action": "prune", "ranges": [{"start": 1, "end": 6}]}, messages)
    messages.append({"role": "user", "content": "steer", "api_content": "STEER"})
    assert state.rollback(agent, messages, HistoryError(422))
    assert messages[6]["api_content"] == "CURRENT"
    assert messages[-1]["api_content"].startswith("STEER\n\n[harness] Context prune rolled back")
    assert messages[-1]["api_content"].count("Context prune rolled back") == 1


def test_concurrent_flush_never_publishes_unaccepted_summary(agent, tmp_path, monkeypatch):
    import queue
    import threading
    from agent.context_pruning import runtime as module

    store = attach_store(agent, tmp_path)
    messages = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    messages.append({"role": "user", "content": "current"})
    agent._flush_messages_to_session_db(messages)
    state = agent._context_prune
    state.bind_turn(messages, 6)
    edited, release = threading.Event(), threading.Event()
    acquired = queue.Queue()
    real_lock = agent._session_persist_lock

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "flush-during-prune":
                immediate = real_lock.acquire(blocking=False)
                acquired.put(immediate)
                if not immediate:
                    real_lock.acquire()
            else:
                real_lock.acquire()
            return self

        def __exit__(self, *args):
            real_lock.release()

    agent._session_persist_lock = ObservedLock()
    tool = module.context_prune_tool

    def pause_after_edit(*args, **kwargs):
        result = tool(*args, **kwargs)
        edited.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(module, "context_prune_tool", pause_after_edit)
    prune = threading.Thread(target=lambda: state.tool(agent, {
        "action": "prune", "ranges": [{"start": 1, "end": 6, "summary": "UNACCEPTED"}],
    }, messages))
    flush = threading.Thread(name="flush-during-prune", target=lambda: agent._flush_messages_to_session_db(messages))
    try:
        prune.start()
        assert edited.wait(10)
        flush.start()
        immediate = acquired.get(timeout=10)
        # With a broken publication fence, finish that flush before allowing custody
        # publication, so the regression deterministically persists the candidate.
        if immediate:
            flush.join(10)
        release.set()
        prune.join(10)
        flush.join(10)
        assert not prune.is_alive() and not flush.is_alive()
        state.cancel(agent, messages)
        assert "UNACCEPTED" not in json.dumps(conversation(store, agent.session_id))
        assert "stale-result-canary " * 10 in json.dumps(conversation(store, agent.session_id))
    finally:
        release.set()
        prune.join(10)
        if flush.ident is not None:
            flush.join(10)

@pytest.mark.parametrize("committed", [False, True])
def test_archive_failure_never_replays_or_flushes_an_uncertain_commit(agent, tmp_path, monkeypatch, committed):
    store = attach_store(agent, tmp_path)
    history = conversation(store, agent.session_id, ConversationRequest(include_row_ids=True))
    original_commit = agent._context_prune._commit
    calls = []
    original_flush = agent._flush_messages_to_session_db
    after_commit_flushes = []

    def failing_commit(owner, source, messages):
        calls.append(True)
        if committed:
            original_commit(owner, source, messages)
        raise OSError("lost archive response")

    def flush(messages, *args, **kwargs):
        if calls:
            after_commit_flushes.append(True)
        return original_flush(messages, *args, **kwargs)

    monkeypatch.setattr(agent._context_prune, "_commit", failing_commit)
    monkeypatch.setattr(agent, "_flush_messages_to_session_db", flush)
    agent.client.chat.completions.create.side_effect = [
        response("prune", [{"start": 1, "end": 6, "summary": "archived"}]), response(),
    ]
    result = agent.run_conversation("current task", conversation_history=history)
    assert result["failure_reason"] == "session_persistence_failed"
    assert len(calls) == 1
    assert agent.client.chat.completions.create.call_count == 2
    assert after_commit_flushes == []
    assert not agent._context_prune.pending
    active = json.dumps(conversation(store, agent.session_id))
    assert ("[harness] Context pruned: archived" in active) == committed
    full = json.dumps(transcript_rows(store, agent.session_id, TranscriptRead(view=TranscriptView.ALL)))
    assert "stale-result-canary " * 10 in full


def test_rejected_restoration_is_not_retried_again(agent):
    agent.client.chat.completions.create.side_effect = [
        response("prune", [{"start": 1, "end": 6}]), HistoryError(422), HistoryError(422),
    ]
    result = agent.run_conversation("current task", conversation_history=old_history())
    assert result.get("failed") is True
    assert agent.client.chat.completions.create.call_count == 3
    assert not agent._context_prune.pending


def test_overflow_compression_restores_pending_before_running_automatic_protection(agent, monkeypatch):
    from agent import conversation_compression
    messages = old_history() + [{"role": "user", "content": "current"}]
    state = agent._context_prune
    state.bind_turn(messages, 6)
    state.tool(agent, {"action": "prune", "ranges": [{"start": 1, "end": 6}]}, messages)
    observed = []

    def compress(owner, rows, system, **kwargs):
        observed.extend(deepcopy(rows))
        return rows, system

    monkeypatch.setattr(conversation_compression, "compress_context", compress)
    agent._compress_context(messages, "fixed", approx_tokens=1000000, bypass_cooldown=True)
    assert not state.pending
    assert "stale-result-canary " * 10 in json.dumps(observed)


def test_usage_less_acceptance_has_unknown_cache_ratio(agent, caplog):
    messages = old_history() + [{"role": "user", "content": "current"}]
    state = agent._context_prune
    state.bind_turn(messages, 6)
    state.tool(agent, {"action": "prune", "ranges": [{"start": 1, "end": 6}]}, messages)
    with caplog.at_level(logging.INFO):
        assert state.accept(agent, messages, response())
    assert telemetry(caplog)[-1]["post_prune_cache_hit_ratio"] is None
