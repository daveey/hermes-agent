"""Queued human input keeps its honest provenance to the drained turn (owner release needs it).

A typed Desktop prompt that lands mid-turn (or behind the update hold) is queued and drained later; the drain
must run it with ``input_origin == "human"``. Unknown/agent/authored arrivals never inherit it, and queued
text never merges across origins.
"""

from __future__ import annotations

import types

import pytest

from tests.tui_gateway import test_human_input as input_tests
from tests.tui_gateway.test_human_input import _session, _submit_on
from tui_gateway import server

turn_env = input_tests.turn_env

@pytest.fixture()
def drain_env(turn_env, monkeypatch):
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda sid, session, **k: None)
    return turn_env


def _busy_agent(seen):
    agent = types.SimpleNamespace(session_id="session-key", clear_interrupt=lambda: None)
    agent.run_conversation = lambda message, **kw: (
        seen.append((message, getattr(agent, "_input_origin", "<unset>"))) or {"final_response": "ok"})
    return agent


def test_enqueue_keeps_origin_and_never_merges_across_origins():
    session = {}
    server._enqueue_prompt(session, "a", "t", input_origin="human")
    server._enqueue_prompt(session, "b", "t", input_origin="human")
    server._enqueue_prompt(session, "c", "t", input_origin="")
    server._enqueue_prompt(session, "d", "t", input_origin="agent")
    assert session["queued_prompt"]["text"] == "a\n\nb" and session["queued_prompt"]["input_origin"] == "human"
    assert [(e["text"], e.get("input_origin", "")) for e in session["queued_prompts"]] == [("c", ""), ("d", "agent")]


def test_enqueue_unknown_head_not_upgraded_by_human():
    session = {}
    server._enqueue_prompt(session, "x", "t")
    server._enqueue_prompt(session, "typed", "t", input_origin="human")
    assert session["queued_prompt"]["text"] == "x" and "input_origin" not in session["queued_prompt"]
    assert session["queued_prompts"][0]["input_origin"] == "human"


@pytest.mark.parametrize("client_kind,expected", [(None, "human"), ("agent", "agent")])
def test_busy_prompt_submit_queues_then_drain_runs_with_submit_origin(drain_env, monkeypatch, client_kind, expected):
    seen: list = []
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    session = _session(_busy_agent(seen), running=True)
    resp = _submit_on(client_kind, session, "release it")
    assert resp["result"]["status"] == "queued", resp
    assert session["queued_prompt"]["input_origin"] == expected
    session["running"] = False
    assert server._drain_queued_prompt("rid", "origin-sid", session) is True
    assert seen == [("release it", expected)]


def test_injected_queue_entry_drains_with_no_inferred_origin(drain_env):
    seen: list = []
    session = _session(_busy_agent(seen))
    server._enqueue_prompt(session, "notice", None)
    assert server._drain_queued_prompt("rid", "origin-sid", session) is True
    assert seen == [("notice", "")]


def test_drain_forwards_origin_to_compute_host(monkeypatch):
    calls: list = []
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda s, *a, **k: True)
    monkeypatch.setattr(server, "_submit_prompt_to_compute_host",
                        lambda *a, **k: calls.append(k) or {"result": {}})
    session = _session(types.SimpleNamespace(), running=True)
    queued = {"text": "go", "transport": None, "input_origin": "human"}
    server._dispatch_claimed_queue("r", "sid", session, queued, int(session.get("_queued_prompt_generation", 0)))
    assert calls and calls[0]["input_origin"] == "human"
