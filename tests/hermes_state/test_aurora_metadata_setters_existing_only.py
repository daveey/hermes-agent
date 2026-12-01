"""clear_session_activity_labels / set_expiry_finalized must never resurrect a deleted session.

Both setters use the control plane's generic ``PATCH /v1/sessions/{id}``: it locks
the exact row, merges ``metadata`` server-side and answers ``404 "Session <id> not
found"`` for a missing row. The shared fake mirrors the real route's contract
(hermes-control-plane ``routes/sessions.py::update_session``); the fixture injects
only response failures and a concurrent deletion at the request boundary.
"""
from __future__ import annotations

import json
import re

import httpx
import pytest

from hermes_cli import aurora_sessions
from tests.hermes_cli.test_aurora_sessions import fake_cp
from tests.hermes_state import test_aurora_fidelity as fidelity_tests

primary = fidelity_tests._primary_fixture
_ = fake_cp

_SESSION_PATH = re.compile(r"^/v1/sessions/([^/]+)$")


@pytest.fixture(name="cp_patch")
def _cp_patch(primary, monkeypatch):
    """Emulate real CP ``PATCH /v1/sessions/{id}`` (existing-only metadata merge)."""
    db, cp = primary
    client = aurora_sessions._get_client()
    original = client.send
    seen: list[tuple[str, str]] = []
    mode = {"status": None, "body": None, "before_write": None}

    def send(request, **kwargs):
        match = _SESSION_PATH.match(request.url.path)
        if request.method == "PATCH" and match:
            sid = match.group(1)
            seen.append(("PATCH", sid))
            if mode["before_write"]:  # concurrent deleter wins the race
                mode["before_write"](sid)
            if mode["status"] is not None:
                cp.requests.append(("PATCH", request.url.path, json.loads(request.content)))
                return httpx.Response(mode["status"], json=mode["body"], request=request)
        return original(request, **kwargs)

    monkeypatch.setattr(client, "send", send)
    cp.requests.clear()
    return db, cp, mode, seen


def _setter(db, which):
    if which == "labels":
        return lambda sid: db.clear_session_activity_labels(sid)
    return lambda sid: db.set_expiry_finalized(sid, True)


def _writes(cp, methods=("PUT", "POST")):
    return [r for r in cp.requests if r[0] in methods and not r[1].endswith("/messages")]


@pytest.mark.parametrize("which", ["labels", "expiry"])
def test_deleted_before_write_stays_deleted(cp_patch, which):
    db, cp, _mode, seen = cp_patch
    assert db.delete_session("fidelity")
    assert "fidelity" not in cp.sessions
    cp.requests.clear()

    _setter(db, which)("fidelity")  # no raise: nothing to update

    assert seen == [("PATCH", "fidelity")]
    assert [r[0] for r in cp.requests] == ["PATCH"]  # no PUT, no GET-then-write
    assert "fidelity" not in cp.sessions
    assert db.get_session("fidelity") is None


@pytest.mark.parametrize("which", ["labels", "expiry"])
def test_delete_racing_between_check_and_write_stays_deleted(cp_patch, which):
    db, cp, mode, seen = cp_patch
    mode["before_write"] = lambda sid: cp.sessions.pop(sid, None)

    _setter(db, which)("fidelity")

    assert "fidelity" not in cp.sessions
    assert seen == [("PATCH", "fidelity")]
    assert not [r for r in cp.requests if r[0] == "PUT"]


@pytest.mark.parametrize("which", ["labels", "expiry"])
def test_never_get_before_write(cp_patch, which):
    db, cp, _mode, _seen = cp_patch
    _setter(db, which)("fidelity")
    assert [r[0] for r in cp.requests] == ["PATCH"]


def test_existing_session_labels_cleared_and_other_metadata_preserved(cp_patch):
    db, cp, _mode, _seen = cp_patch
    meta = cp.sessions["fidelity"].setdefault("metadata", {})
    meta.update(last_activity_description="running tool", last_activity_provenance="tool",
                keep="me")
    db.clear_session_activity_labels("fidelity")
    meta = cp.sessions["fidelity"]["metadata"]
    assert meta["last_activity_description"] is None
    assert meta["last_activity_provenance"] is None
    assert meta["keep"] == "me"
    assert [r[0] for r in cp.requests] == ["PATCH"]


@pytest.mark.parametrize("finalized,expected", [(True, 1), (False, 0)])
def test_existing_session_expiry_finalized_set(cp_patch, finalized, expected):
    db, cp, _mode, _seen = cp_patch
    db.set_expiry_finalized("fidelity", finalized)
    assert [r[0] for r in cp.requests] == ["PATCH"]
    assert cp.sessions["fidelity"]["metadata"]["expiry_finalized"] == expected
    assert db.get_session("fidelity")["expiry_finalized"] == expected


@pytest.mark.parametrize("which", ["labels", "expiry"])
def test_empty_session_id_is_a_noop(cp_patch, which):
    db, cp, _mode, seen = cp_patch
    _setter(db, which)("")
    assert seen == [] and cp.requests == []


@pytest.mark.parametrize("which", ["labels", "expiry"])
@pytest.mark.parametrize("status,body", [
    (404, {"detail": "Not Found"}),  # route missing on an old control plane
    (404, {}),
    (500, {"detail": "boom"}),
    (503, {}),
])
def test_other_failures_raise_and_never_fall_back_to_upsert(cp_patch, which, status, body):
    db, cp, mode, _seen = cp_patch
    mode["status"], mode["body"] = status, body
    with pytest.raises((aurora_sessions.AuroraSessionsError, aurora_sessions.AuroraRuntimeRefusal)):
        _setter(db, which)("fidelity")
    assert not [r for r in cp.requests if r[0] == "PUT"]
    assert "last_activity_description" not in cp.sessions["fidelity"].get("metadata", {})
