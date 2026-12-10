"""Interactive RPCs share one browse deadline and expose transient store failures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from persistence.core.errors import CorruptStoreError, StoreUnavailable, TransientStoreError
from persistence.core.read_budget import read_budget, remaining_timeout
from tui_gateway import server


def _request(method, **params):
    return server.handle_request({"id": "browse", "method": method, "params": params})


def _unavailable():
    # The transport's retry hint is metadata, not permission to replay writes.
    exc = StoreUnavailable("remote store temporarily offline")
    exc.retry_after_ms = 1250
    return exc


def _assert_unavailable(response):
    error = response["error"]
    assert error["data"]["code"] == "storage_unavailable"
    assert error["data"]["cause"] == "store_unavailable"
    assert error["data"]["transient"] is True
    assert error["data"]["retry_after_ms"] == 1250
    assert "doctor" not in error["message"].lower()


@pytest.mark.parametrize("method", ["session.list", "session.most_recent", "session.history", "session.resume"])
def test_interactive_read_has_request_local_budget(monkeypatch, method):
    observed = []

    def read(rid, params):
        observed.append(remaining_timeout(60))
        return server._err(rid, 4007, "not found")

    monkeypatch.setitem(server._methods, method, read)
    _request(method, **({"session_id": "stored"} if method in {"session.history", "session.resume"} else {}))
    assert 0 < observed[0] <= 8
    assert remaining_timeout(60) == 60


def test_nested_read_keeps_earlier_deadline(monkeypatch):
    observed = []
    monkeypatch.setitem(server._methods, "session.list", lambda rid, params: observed.append(remaining_timeout(60)))
    with read_budget(0.5):
        _request("session.list")
    assert 0 < observed[0] <= 0.5


def test_read_budget_does_not_bind_an_unrelated_thread(monkeypatch):
    def read(rid, params):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(remaining_timeout, 60).result(timeout=5) == 60
        return server._err(rid, 4007, "not found")

    monkeypatch.setitem(server._methods, "session.list", read)
    _request("session.list")


def test_non_read_rpc_has_no_browse_budget(monkeypatch):
    def write(rid, params):
        assert remaining_timeout(60) == 60
        return server._err(rid, 4007, "not found")

    monkeypatch.setitem(server._methods, "session.delete", write)
    _request("session.delete", session_id="stored")


def test_dispatch_runtime_outage_does_not_mutate_open_error(monkeypatch):
    monkeypatch.setattr(server, "_db_error", "original open failure")
    monkeypatch.setitem(server._methods, "session.list", Mock(side_effect=_unavailable()))
    _assert_unavailable(_request("session.list"))
    assert server._db_error == "original open failure"
    assert remaining_timeout(60) == 60


def test_dispatch_preserves_non_outage_persistence_error(monkeypatch):
    monkeypatch.setitem(server._methods, "session.list", Mock(side_effect=CorruptStoreError("damaged")))
    with pytest.raises(CorruptStoreError, match="damaged"):
        _request("session.list")
    assert remaining_timeout(60) == 60


def test_dispatch_accepts_neutral_unavailable_cause(monkeypatch):
    exc = TransientStoreError("remote overload", cause="store_unavailable")
    monkeypatch.setitem(server._methods, "session.list", Mock(side_effect=exc))
    data = _request("session.list")["error"]["data"]
    assert data["code"] == "storage_unavailable"
    assert data["transient"] is True
    assert "retry_after_ms" not in data


@pytest.mark.parametrize("phase", ["open", "context", "locate"])
def test_resume_context_failure_is_structured_and_releases_owned_store(monkeypatch, phase):
    db = SimpleNamespace(close=Mock())
    monkeypatch.setattr(server, "_profile_home", lambda *_: None)
    monkeypatch.setattr(server, "_profile_session_db", Mock(side_effect=_unavailable()) if phase == "open" else lambda *_: (db, True))
    monkeypatch.setattr(server, "_persistence_beside", Mock(side_effect=_unavailable()) if phase == "context" else lambda *_: object())
    monkeypatch.setattr(server, "_resume_locate", Mock(side_effect=_unavailable()))
    monkeypatch.setattr(server, "_release_persistence", Mock())
    _assert_unavailable(_request("session.resume", session_id="stored"))
    assert db.close.call_count == (0 if phase == "open" else 1)


@pytest.mark.parametrize("helper", ["_resume_cold", "_resume_eager", "_resume_lazy"])
def test_resume_local_history_catcher_keeps_retry_metadata(monkeypatch, helper):
    ctx = SimpleNamespace(rid="resume", profile_home=None, mint=lambda **_: ("runtime", "cli", ""),
                          restore=Mock(side_effect=_unavailable()), target="stored",
                          persistence=SimpleNamespace(sessions=SimpleNamespace(retire_undrained_queue_rows=Mock(side_effect=_unavailable()))))
    monkeypatch.setattr(server, "_profile_build_scope", lambda *_: nullcontext())
    _assert_unavailable(getattr(server, helper)(ctx))


def test_session_list_local_catcher_keeps_retry_metadata(monkeypatch):
    monkeypatch.setattr(server, "_profile_db", lambda *_: nullcontext(object()))
    monkeypatch.setattr(server, "_persistence_for", lambda *_: nullcontext(object()))
    monkeypatch.setattr(server, "_session_list_by_title", Mock(side_effect=_unavailable()))
    _assert_unavailable(_request("session.list", title="stored"))


def test_open_outage_keeps_request_error_instead_of_shared_db_error(monkeypatch):
    import persistence_assembly

    monkeypatch.setattr(server, "_db", None)
    monkeypatch.setattr(server, "_db_error", "original open failure")
    monkeypatch.setattr(persistence_assembly, "open_persistence", Mock(side_effect=_unavailable()))
    _assert_unavailable(_request("session.list"))
    assert server._db_error == "original open failure"


def test_foreign_resume_open_preserves_outage_type(monkeypatch, tmp_path):
    import persistence_assembly

    monkeypatch.setattr(server, "_profile_home", lambda *_: tmp_path)
    monkeypatch.setattr(persistence_assembly, "open_persistence", Mock(side_effect=_unavailable()))
    _assert_unavailable(_request("session.resume", session_id="stored", profile="foreign"))


def test_most_recent_does_not_turn_outage_into_no_sessions(monkeypatch):
    monkeypatch.setattr(server, "_profile_db", lambda *_: nullcontext(object()))
    monkeypatch.setattr(server, "_persistence_for", lambda *_: nullcontext(object()))
    monkeypatch.setattr(server, "_listing_rows", Mock(side_effect=_unavailable()))
    _assert_unavailable(_request("session.most_recent"))


def test_history_does_not_turn_outage_into_stale_memory(monkeypatch):
    session = {"session_key": "stored", "history": []}
    persistence = SimpleNamespace(messages=SimpleNamespace(read_conversation=Mock(side_effect=_unavailable())))
    monkeypatch.setattr(server, "_sess_nowait", lambda *_: (session, None))
    monkeypatch.setattr(server, "_submit_row_target_key", lambda *_: "stored")
    monkeypatch.setattr(server, "_session_db", lambda *_: nullcontext(object()))
    monkeypatch.setattr(server, "_persistence_for", lambda *_: nullcontext(persistence))
    _assert_unavailable(_request("session.history", session_id="runtime"))


def test_real_resume_context_creation_is_inside_read_budget(monkeypatch):
    def open_store(*_):
        assert 0 < remaining_timeout(60) <= 8
        raise _unavailable()

    monkeypatch.setattr(server, "_profile_home", lambda *_: None)
    monkeypatch.setattr(server, "_profile_session_db", open_store)
    _assert_unavailable(_request("session.resume", session_id="stored", eager_build=True))
