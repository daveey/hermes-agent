"""Defense-in-depth guards on `_resume_follow_tip` in `tui_gateway/methods_session.py`.

A misresolved `resolve_resume_target` / compression `tip` redirect must never rebind:
- a non-kanban interactive session onto a kanban-owned session (which would immediately trip
  `_resume_guard` 4132 or attach the user to a worker transcript), or
- a visible session (`hidden=False`) onto a hidden child (`hidden=True`).
"""

import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_original_stdout = sys.stdout


@pytest.fixture(autouse=True)
def _restore_stdout():
    yield
    sys.stdout = _original_stdout


@pytest.fixture()
def server():
    import tui_gateway.server_requests
    import tui_gateway.transport
    with patch.dict("sys.modules", {
        "hermes_constants": MagicMock(get_hermes_home=MagicMock(return_value="/tmp/hermes_test")),
        "hermes_cli.env_loader": MagicMock(),
        "hermes_cli.banner": MagicMock(),
        "hermes_state": MagicMock(),
    }):
        import importlib
        mod = importlib.import_module("tui_gateway.server")

    methods = dict(mod._methods)
    real_stdout = mod._real_stdout
    yield mod
    mod._methods.clear()
    mod._methods.update(methods)
    mod._real_stdout = real_stdout
    for sid in list(mod._sessions):
        mod._close_session_by_id(sid, end_reason="test_cleanup")
    from tui_gateway import server_requests
    server_requests.reset_for_tests()
    mod._live_transports.clear()


class _RedirectDB:
    """Fake profile session store with configurable rows, tip redirects, and kanban ownership."""

    def __init__(self, rows: dict[str, dict], redirects: dict[str, str], kanban_ids: set[str] | None = None):
        self.rows = rows
        self.redirects = redirects
        self.kanban_ids = set(kanban_ids or ())
        self.reads = []
        self.sessions = SimpleNamespace(
            get=self._get,
            get_by_title=lambda _title: None,
            is_kanban_owned=self._is_kanban_owned,
            retire_undrained_queue_rows=lambda _session_id: 0,
        )
        self.lineage = SimpleNamespace(
            resolve_resume_target=lambda session_id: self.redirects.get(session_id, session_id),
            tip=lambda session_id: self.redirects.get(session_id, session_id),
            ancestor_display_prefix=lambda _session_id: (),
        )
        self.messages = SimpleNamespace(
            assert_resume_safe=self._assert_resume_safe,
            read_resume_conversations=lambda _session_id: SimpleNamespace(model=(), display=()),
            read_conversation=self._read_conversation,
        )

    def _get(self, session_id):
        row = self.rows.get(session_id)
        if row is None:
            return None
        return SimpleNamespace(as_session_row=lambda: dict(row))

    def _is_kanban_owned(self, session_id):
        self.reads.append(("kanban-probe", session_id))
        return session_id in self.kanban_ids

    def _assert_resume_safe(self, session_id, **_kwargs):
        self.reads.append(("size-guard", session_id))
        return 0

    def _read_conversation(self, session_id, _request=None):
        self.reads.append(("tip", session_id))
        return ()


def _resume(server, monkeypatch, db, session_id):
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_persistence_beside", lambda store: store)
    monkeypatch.setattr(server, "_release_persistence", lambda _handle: None)
    return server.handle_request({
        "id": f"r-{session_id}",
        "method": "session.resume",
        "params": {"session_id": session_id, "omit_messages": True},
    })


@pytest.mark.parametrize(
    ("tip_id", "tip_row", "kanban_ids"),
    [
        ("card_sess_t_123", {"id": "card_sess_t_123", "source": "desktop", "hidden": 0}, set()),
        ("tip-source-kanban", {"id": "tip-source-kanban", "source": "kanban", "hidden": 0}, set()),
        ("tip-owned-kanban", {"id": "tip-owned-kanban", "source": "desktop", "hidden": 0}, {"tip-owned-kanban"}),
        (
            "tip-role-kanban",
            {"id": "tip-role-kanban", "source": "desktop", "hidden": 0, "metadata": {"session_role": "card_working_session"}},
            set(),
        ),
    ],
)
def test_follow_tip_refuses_non_kanban_to_kanban_redirect(server, monkeypatch, caplog, tip_id, tip_row, kanban_ids):
    """Non-kanban desktop session whose resolve_resume_target points at a kanban-owned session
    keeps its original target, logs a warning, and avoids a 4132 refusal."""
    db = _RedirectDB(
        rows={
            "desktop-1": {"id": "desktop-1", "source": "desktop", "hidden": 0},
            tip_id: tip_row,
        },
        redirects={"desktop-1": tip_id},
        kanban_ids=kanban_ids,
    )

    with caplog.at_level(logging.WARNING):
        response = _resume(server, monkeypatch, db, "desktop-1")

    assert "error" not in response, response
    assert response["result"]["resumed"] == "desktop-1"
    assert ("tip", "desktop-1") in db.reads
    assert ("tip", tip_id) not in db.reads
    assert any(
        f"Refusing resume redirect desktop-1 -> {tip_id}: target is kanban-owned while requested session is not"
        in rec.getMessage()
        for rec in caplog.records
    )


def test_follow_tip_refuses_visible_to_hidden_redirect(server, monkeypatch, caplog):
    """Visible desktop session (`hidden=False`) refuses redirect to a `hidden=True` child."""
    db = _RedirectDB(
        rows={
            "desktop-vis": {"id": "desktop-vis", "source": "desktop", "hidden": 0},
            "child-hidden": {"id": "child-hidden", "source": "desktop", "hidden": 1},
        },
        redirects={"desktop-vis": "child-hidden"},
    )

    with caplog.at_level(logging.WARNING):
        response = _resume(server, monkeypatch, db, "desktop-vis")

    assert "error" not in response, response
    assert response["result"]["resumed"] == "desktop-vis"
    assert ("tip", "desktop-vis") in db.reads
    assert ("tip", "child-hidden") not in db.reads
    assert any(
        "Refusing resume redirect desktop-vis -> child-hidden: target is hidden while requested session is visible"
        in rec.getMessage()
        for rec in caplog.records
    )


def test_follow_tip_allows_hidden_to_hidden_continuation(server, monkeypatch):
    """Hidden parent (`hidden=True`) with a hidden non-kanban compression continuation still follows `tip`."""
    db = _RedirectDB(
        rows={
            "hidden-parent": {"id": "hidden-parent", "source": "desktop", "hidden": 1},
            "hidden-tip": {"id": "hidden-tip", "source": "desktop", "hidden": 1},
        },
        redirects={"hidden-parent": "hidden-tip"},
    )

    response = _resume(server, monkeypatch, db, "hidden-parent")

    assert "error" not in response, response
    assert response["result"]["resumed"] == "hidden-tip"
    assert ("tip", "hidden-tip") in db.reads


def test_follow_tip_allows_normal_visible_desktop_continuation(server, monkeypatch):
    """Normal visible `desktop -> desktop` compression continuation still follows `tip`."""
    db = _RedirectDB(
        rows={
            "desktop-p": {"id": "desktop-p", "source": "desktop", "hidden": 0},
            "desktop-tip": {"id": "desktop-tip", "source": "desktop", "hidden": 0},
        },
        redirects={"desktop-p": "desktop-tip"},
    )

    response = _resume(server, monkeypatch, db, "desktop-p")

    assert "error" not in response, response
    assert response["result"]["resumed"] == "desktop-tip"
    assert ("tip", "desktop-tip") in db.reads


@pytest.mark.parametrize("session_id", ["worker-1", "card_sess_t_123"])
def test_direct_resume_of_kanban_session_still_refused_4132(server, monkeypatch, session_id):
    """Direct resume of a kanban-owned session is still refused with 4132 by `_resume_guard`."""
    db = _RedirectDB(
        rows={session_id: {"id": session_id, "source": "kanban", "hidden": 1}},
        redirects={},
        kanban_ids={session_id},
    )

    response = _resume(server, monkeypatch, db, session_id)

    err = response.get("error") or {}
    assert err.get("code") == 4132, response
    assert "Kanban" in err.get("message", "")
    assert ("tip", session_id) not in db.reads
