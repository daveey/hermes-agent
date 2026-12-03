"""Verify session.workspace.move stamps cwd_source='workspace_move' on session.info."""

from __future__ import annotations

import contextlib
from tui_gateway import server


def test_workspace_move_stamps_cwd_source_on_session_info(monkeypatch, tmp_path):
    target = "stored-workspace-move-source"
    new_cwd = tmp_path / "dest-project"
    new_cwd.mkdir()

    class _FakeSessions:
        def get(self, session_id):
            return {"id": session_id}

        def update_cwd(self, session_id, cwd, git_branch=None, git_repo_root=None, *, replace_git_meta=False):
            return None

    class _FakePersistence:
        sessions = _FakeSessions()

    class _FakeDB:
        def close(self):
            pass

    @contextlib.contextmanager
    def _fake_db(_params, *, writer=False):
        yield _FakeDB()

    @contextlib.contextmanager
    def _fake_persistence(_db):
        yield _FakePersistence()

    monkeypatch.setattr(server, "_profile_db", _fake_db)
    monkeypatch.setattr(server, "_persistence_for", _fake_persistence)
    monkeypatch.setattr(server.git_probe, "branch", lambda _cwd: "main")
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda _cwd: str(new_cwd))
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)

    emitted: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(server, "_emit", lambda kind, sid, payload: emitted.append((kind, sid, payload)))

    live = {"session_key": target, "running": False, "cwd": str(tmp_path / "old-project")}
    monkeypatch.setitem(server._sessions, "live-sid-move-source", live)

    res = server._methods["session.workspace.move"]("rid", {"session_key": target, "cwd": str(new_cwd)})
    assert "error" not in res, res
    assert any(
        kind == "session.info"
        and sid == "live-sid-move-source"
        and payload.get("cwd") == str(new_cwd)
        and payload.get("cwd_source") == "workspace_move"
        for kind, sid, payload in emitted
    ), emitted
