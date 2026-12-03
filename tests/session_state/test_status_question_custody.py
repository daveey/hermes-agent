"""A control-plane human ask keeps its actual question, and a control wait its label, through the real
refresh + store path, with no canonical request bound to it. [daveey]"""
import pytest

import hermes_state_outcome as so
from hermes_session_state_requests import register_request_provider

QUESTION = "Which region should the migration run in?"
OWNER = {"gatewayId": "install:example", "profile": "default", "storedSessionId": "chat"}


def _ask(**extra):
    return {"id": "us:aa69574842", "question": QUESTION, "choices": ["eu-west", "us-east"], "state": "open", **extra}


def _say(db):
    db.append_message("chat", role="user", content="plan the migration")
    db.append_message("chat", role="assistant", content="ok")


def test_unbound_control_ask_keeps_its_question_in_status_items_and_store(db, store):
    _say(db)
    so.register_outcome_provider("steps", lambda sid: {"decision_items": [_ask()]})
    status = so.refresh_outcome("chat", "manual", db=db)["status"]
    assert (status["kind"], status["presentation"]) == (
        "decision", {"stripe": "stuck", "reason_codes": ["human_ask"]})
    assert [(i["id"], i["question"], [c["label"] for c in i["choices"]]) for i in status["items"]] == [
        ("us:aa69574842", QUESTION, ["eu-west", "us-east"])]
    state = store.recompute("chat")
    assert [(a["id"], a["question"]) for a in state["asks"]] == [("us:aa69574842", QUESTION)]
    assert [r["title"] for r in state["sections"]["needs_you"]] == [QUESTION]
    assert state["header"]["status"] == "needs_you"


def test_control_ask_bound_to_an_absent_canonical_request_stays_visible(db, store):
    _say(db)
    ref = {"request_id": "request-one", **OWNER}
    so.register_outcome_provider("steps", lambda sid: {"decision_items": [_ask(request_ref=ref)]})
    dispose = register_request_provider("canonical", lambda context: [])
    try:
        status = so.refresh_outcome("chat", "manual", db=db)["status"]
        assert [(i["question"], i["request_ref"]) for i in status["items"]] == [(QUESTION, ref)]
        assert [a["question"] for a in store.recompute("chat")["asks"]] == [QUESTION]
    finally:
        dispose()


@pytest.mark.parametrize("state", ["queued", "waiting", None])
def test_control_wait_label_reaches_status_on(db, state):
    _say(db)
    wait = {"kind": "capacity", "id": "us:bb", "label": "Waiting for a GPU slot", **({"state": state} if state else {})}
    so.register_outcome_provider("steps", lambda sid: {"waiting_on": [wait]})
    status = so.refresh_outcome("chat", "manual", db=db)["status"]
    assert status["kind"] == "waiting"
    assert [(w["id"], w["label"]) for w in status["on"]] == [("control:us:bb", "Waiting for a GPU slot")]


def test_a_human_ask_outranks_a_labelled_wait_without_losing_either(db):
    _say(db)
    wait = {"kind": "capacity", "id": "us:bb", "label": "Waiting for a GPU slot", "state": "queued"}
    so.register_outcome_provider("steps", lambda sid: {"decision_items": [_ask()], "waiting_on": [wait]})
    outcome = so.refresh_outcome("chat", "manual", db=db)
    assert [i["question"] for i in outcome["status"]["items"]] == [QUESTION]
    assert [i["question"] for i in outcome["items"]] == [QUESTION]
