"""Contracts for the core-owned panel port before the store adapter cutover."""
from copy import deepcopy

import pytest

from hermes_session_state_panel import reduce_panel

NOW = 1800000000


def bundle(row):
    return {"gateway": "fixture-gateway", "profile": "default", "session": "chat",
            "computed_at": NOW, "tasks": [row], "cards": {}, "requests": []}


def card(**extra):
    return {"id": "t_abc", "title": "Build", "board": "default", "status": "scheduled", **extra}


@pytest.mark.parametrize("kind", ["ci", "deploy", "clock"])
def test_producer_wait_and_stale_category(kind):
    on = {"ci": "ci run 123", "deploy": "deploy hub release", 
          "clock": "the clock until 2027-01-15 09:00 UTC (soak window)"}[kind]
    row = card(wait={"wait_kind": kind, "waiting_on": on, "wait_state": "external_unknown"})
    live = reduce_panel(bundle(row), now=NOW, wire=True)
    assert live["sections"]["waiting"][0]["wait_kind"] == kind
    stale = reduce_panel(bundle({**row, "stale": True}), now=NOW, wire=True)
    view = stale["sections"]["waiting"][0]
    assert "wait_kind" not in view
    assert view["last_wait_kind"] == kind
    assert "status unknown" in view["detail"]
    assert stale["header"]["pips"][0]["last_wait_kind"] == kind


@pytest.mark.parametrize("age, section", [(599, "waiting"), (600, "waiting"), (601, "stuck")])
def test_triage_strict_current_episode(age, section):
    row = card(status="triage", triage_entered_at=NOW-age,
               events=[{"kind": "decision_retained", "payload": {"disposition": {
                   "reason": "scope_stopped", "next_step": "review the stopped work"}}}])
    model = reduce_panel(bundle(row), now=NOW, wire=True)
    view = model["sections"][section][0]
    assert "waiting on this chat's agent" in view["detail"]
    assert not model["sections"]["needs_you"]
    assert (view.get("attention") == "triage_overdue") == (age > 600)


def test_bound_request_and_retirement():
    row = card(status="blocked", block_kind="needs_input", human_request={
        "action": "Choose", "why_human": "Only you can: choose the scope.", "interaction": "reply",
        "evidence": "The two scopes have different costs.",
        "scope": "Situation: Select scope.\nOptions:\nA) Small: reversible\nB) Large: costly\nRecommend: A - less work"})
    request = {"requestId": "req-one", "revision": 2, "state": "open",
               "owner": {"gatewayId": "fixture-gateway", "profile": "default", "storedSessionId": "chat"},
               "aliases": [{"type": "kanban", "id": "t_abc", "gatewayId": "fixture-gateway",
                            "profile": "default", "board": "default"}],
               "choices": [{"id": "small", "label": "A: Small"}, {"id": "large", "label": "B: Large"}]}
    inputs = {**bundle(row), "requests": [request]}
    model = reduce_panel(inputs, now=NOW, wire=True)
    ask = model["sections"]["needs_you"][0]
    assert ask["request_id"] == "req-one"
    assert ask["request_revision"] == 2
    assert [o["choice_id"] for o in ask["options"][:2]] == ["small", "large"]
    request["state"] = "dismissed"
    retired = reduce_panel(inputs, now=NOW, wire=True)
    assert not retired["sections"]["needs_you"]
    assert "dismissed" in retired["sections"]["waiting"][0]["detail"]


def test_pure_deterministic_wire_model(monkeypatch):
    import builtins
    import io
    import sqlite3
    import time

    inputs = bundle(card(wait={"waiting_on": "ci run 123", "waiting_since": NOW-60}))
    before = deepcopy(inputs)
    expected = reduce_panel(inputs, now=NOW, wire=True)

    def forbidden(*args, **kwargs):
        pytest.fail("reducer performed I/O or read the clock")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(io, "open", forbidden)
        patch.setattr(sqlite3, "connect", forbidden)
        patch.setattr(time, "time", forbidden)
        assert reduce_panel(inputs, now=NOW, wire=True) == expected
        assert reduce_panel(inputs, now=NOW+1, wire=True) == expected
    assert inputs == before
