"""Narrow Aurora submission journal wire validation; real CP/PG tested by its own prerequisite."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from persistence.aurora._base import Context
from persistence.aurora._messages import AuroraMessages
from persistence.core.context import ProfileScope
from persistence.core.errors import CapabilityUnsupported, PermanentStoreError


def _repository(tmp_path, reply, *, read_only=False):
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return reply

    repository = AuroraMessages(Context(SimpleNamespace(request=request),
                                        ProfileScope(profile_dir=tmp_path, name="work"), read_only))
    return repository, calls


def _receipt():
    return {"session_id": "session", "event": {"id": 7, "session_id": "session",
            "event_kind": "prompt.submission", "payload": {"dedupe_key": "identity"}}}


@pytest.mark.parametrize("kind", ["session.deleted", "card.completed", ""])
def test_append_rejects_non_submission_events_without_http(tmp_path, kind):
    repository, calls = _repository(tmp_path, _receipt())
    with pytest.raises(CapabilityUnsupported):
        repository.append_session_event("session", kind, dedupe_key="identity")
    assert calls == []


@pytest.mark.parametrize("sid,key", [("", "identity"), ("session", None), ("session", "")])
def test_append_requires_session_and_dedupe_key(tmp_path, sid, key):
    repository, calls = _repository(tmp_path, _receipt())
    with pytest.raises(ValueError, match="session and dedupe key"):
        repository.append_session_event(sid, "prompt.submission", dedupe_key=key)
    assert calls == []


def test_read_only_cannot_append(tmp_path):
    repository, calls = _repository(tmp_path, _receipt(), read_only=True)
    with pytest.raises(PermanentStoreError, match="read-only"):
        repository.append_session_event("session", "prompt.submission", dedupe_key="identity")
    assert calls == []


@pytest.mark.parametrize("defect", ["missing_reply", "session", "event", "id", "bool_id", "zero_id",
                                    "event_session", "kind", "payload", "dedupe"])
def test_append_receipt_validation(tmp_path, defect):
    reply = deepcopy(_receipt())
    if defect == "missing_reply":
        reply = None
    elif defect == "session":
        reply["session_id"] = "foreign"
    elif defect == "event":
        reply["event"] = None
    else:
        field, value = {"id": ("id", "7"), "bool_id": ("id", True), "zero_id": ("id", 0),
                        "event_session": ("session_id", "foreign"), "kind": ("event_kind", "card.completed"),
                        "payload": ("payload", None), "dedupe": ("payload", {"dedupe_key": "foreign"})}[defect]
        reply["event"][field] = value
    repository, _ = _repository(tmp_path, reply)
    with pytest.raises(PermanentStoreError, match="^Malformed Aurora submission event receipt$"):
        repository.append_session_event("session", "prompt.submission", dedupe_key="identity")


def test_append_scopes_request_and_returns_original_event_id(tmp_path):
    repository, calls = _repository(tmp_path, _receipt())
    assert repository.append_session_event("session", "prompt.submission", "",
                                           {"nonce": "new-attempt"}, dedupe_key="identity") == 7
    assert calls[0][0:2] == ("POST", "/v1/sessions/session/events")
    assert calls[0][2]["body"] == {"profile_name": "work", "event_kind": "prompt.submission", "content": "",
                                    "metadata": {"nonce": "new-attempt"}, "dedupe_key": "identity"}
