"""Regression tests for Bug 1 (profiles kanban annotation), Bug 2 (unified CLI/tool dispatch),
and Bug 4 (AuroraSearch raw query & mute 503 under Aurora primary).
"""

from __future__ import annotations

import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_sessions
from hermes_cli.web_models import SessionMute
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_routers import sessions as sessions_router


def test_bug1_profiles_annotate_kanban_activity_runs_real_aurora_path(monkeypatch) -> None:
    """Bug 1: ``profiles.annotate_kanban_activity(rows, display=True)`` must invoke the real
    (unstubbed) ``annotate_kanban_activity_aurora`` path without AttributeError or TypeError."""
    cards = [
        {
            "id": "t_run_bug1",
            "title": "Active worker",
            "status": "running",
            "lane": "default",
            "owning_session_id": "sess-bug1-run",
            "started_at": "2026-12-01T00:00:00+00:00",
            "updated_at": "2026-12-01T00:05:00+00:00",
        },
        {
            "id": "t_ask_bug1",
            "title": "Needs input",
            "status": "blocked",
            "lane": "default",
            "owning_session_id": "sess-bug1-ask",
            "red": True,
            "block_kind": "human",
            "blocking_question": "Proceed with deploy?",
            "blocked_at": "2026-12-01T00:02:00+00:00",
        },
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path.startswith("/v1/cards/wait-history"):
                payload = {"samples": []}
            elif self.path.startswith("/v1/cards?") and "view=summary" in self.path:
                payload = {"cards": sorted(cards, key=lambda card: card["id"]),
                           "has_more": False, "next_cursor": None}
            elif self.path.startswith("/v1/cards"):
                raise AssertionError("Sidebar must use summary board keysets, not full cards")
            else:
                payload = {}
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
        monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
        ak.invalidate_kanban_cache()
        rows = [
            {"id": "sess-bug1-run", "profile": "default", "archived": False, "muted": False},
            {"id": "sess-bug1-ask", "profile": "default", "archived": False, "muted": False},
        ]
        out = profiles_router.annotate_kanban_activity(rows, display=True)
        assert out is rows
        by_id = {r["id"]: r for r in out}
        assert by_id["sess-bug1-run"]["kanban_running"] == 1
        assert by_id["sess-bug1-run"]["kanban_active"] == 1
        assert by_id["sess-bug1-ask"]["kanban_blocked"] == 1
        assert by_id["sess-bug1-ask"]["needs_you"] == [
            {"kind": "card", "ref": "default/t_ask_bug1", "question": "Proceed with deploy?"}
        ]
        assert by_id["sess-bug1-ask"]["outcome"]["status"]["kind"] == "decision"
    finally:
        ak.invalidate_kanban_cache()
        srv.shutdown()
        srv.server_close()


def test_bug4_search_sessions_passes_raw_query_to_aurora_search(monkeypatch) -> None:
    """Bug 4a: ``search_sessions`` must pass the trimmed raw query (no FTS5 ``*``) to ``AuroraSearch``."""
    recorded_queries: list[str] = []

    class AuroraSearch:
        def search_messages(self, query: str, **_kw: Any):
            recorded_queries.append(query)
            return ()

    class SqliteSearch:
        def search_messages(self, query: str, **_kw: Any):
            recorded_queries.append(query)
            return ()

    def _make_store(search_impl: Any) -> Any:
        return SimpleNamespace(
            sessions=SimpleNamespace(
                search_by_id=lambda *_a, **_kw: (),
                list_sessions=lambda *_a, **_kw: (),
                get=lambda _sid: None,
            ),
            lineage=SimpleNamespace(tip=lambda sid: sid),
            search=search_impl,
            close=lambda: None,
        )

    monkeypatch.setattr(
        sessions_router,
        "_open_session_db_for_profile",
        lambda _profile, *, read_only: _make_store(AuroraSearch()),
    )
    asyncio.run(sessions_router.search_sessions(q="  deploy rollback  ", limit=5))
    assert recorded_queries == ["deploy rollback"]

    recorded_queries.clear()
    monkeypatch.setattr(
        sessions_router,
        "_open_session_db_for_profile",
        lambda _profile, *, read_only: _make_store(SqliteSearch()),
    )
    asyncio.run(sessions_router.search_sessions(q="  deploy rollback  ", limit=5))
    assert recorded_queries == ["deploy* rollback*"]


def test_bug4_mute_session_returns_503_on_aurora_error_under_primary(monkeypatch) -> None:
    """Bug 4b: ``mute_session_endpoint`` catches ``AuroraSessionsError`` and returns HTTP 503 under Aurora primary."""
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setattr(
        aurora_sessions,
        "mute_session",
        lambda *_a, **_kw: (_ for _ in ()).throw(aurora_sessions.AuroraSessionsError("control plane unavailable")),
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            sessions_router.mute_session_endpoint("sess-1", SessionMute(muted=True, profile="default"), None)
        )
    assert exc_info.value.status_code == 503
    assert "control plane unavailable" in str(exc_info.value.detail)


def test_bug2_undeclared_args_and_kw_forwarding(monkeypatch) -> None:
    """Bug 2: ``tools/kanban_tools.py`` routes kanban_wait/kanban_continue and forwards ``origin_intent``."""
    from tools import kanban_tools as kt
    from tools.registry import registry

    assert kt._TOOLS
    assert registry.get_schema("kanban_schedule") is None
    captured: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def fake_dispatch(tool_name, args, *, actor="worker", env=None, client=None, **kw):
        captured.append((tool_name, dict(args), dict(kw)))
        return json.dumps({"ok": True, "source": "aurora", "tool": tool_name})

    monkeypatch.setattr(kt.kanban_aurora_tools, "aurora_tools_enabled", lambda env=None: True)
    monkeypatch.setattr(kt.kanban_aurora_tools, "try_tool_dispatch", fake_dispatch)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_w1")

    wait_res = json.loads(registry.dispatch("kanban_wait", {
        "wait": {"kind": "ci", "target": "owner/repo#1"},
        "deadline_at": "2026-12-03T12:00:00Z",
        "watch": True,
        "replace_existing": True,
    }))
    assert wait_res["ok"] is True

    cont = json.loads(registry.dispatch("kanban_continue", {
        "checkpoint": "step 1",
        "metadata": {"slice": 1},
    }))
    assert cont["ok"] is True

    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID")
    origin_res = json.loads(kt._handle_create(
        {"title": "Origin card", "assignee": "worker"},
        origin_intent={"request_id": "req-1"},
    ))
    assert origin_res["ok"] is True
    assert captured[-1][2]["origin_intent"] == {"request_id": "req-1"}


def test_bug2_kanban_cli_parser_and_unified_routing(monkeypatch, capsys) -> None:
    """Bug 2: ``hermes_cli.kanban.kanban_command`` routes fork verbs & flags without touching SQLite."""
    from hermes_cli import kanban, kanban_db
    from hermes_cli.kanban_parser import build_parser

    root = argparse.ArgumentParser()
    build_parser(root.add_subparsers(dest="command"))

    # Verify new flags/subcommands parse cleanly
    ns_comment = root.parse_args(["kanban", "comment", "--origin-gateway", "hub", "t_1", "hello"])
    assert ns_comment.origin_gateway == "hub"
    ns_edit = root.parse_args(["kanban", "edit", "t_1", "--requires", "linux,git", "--reason", "retarget"])
    assert ns_edit.requires == "linux,git"
    ns_wait = root.parse_args(["kanban", "wait-check", "task", "t_1", "--until", "done", "--from", "running"])
    assert ns_wait.target == "t_1" and ns_wait.since == "running"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/v1/cards/t_1":
                raw = json.dumps({"card": {"id": "t_1", "status": "done", "title": "T"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        # Upstream mode (only control_plane.url set): wait-check routes through aurora_kanban_dispatch
        monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
        monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", url)
        monkeypatch.setattr(kanban_db, "init_db", lambda *a, **k: pytest.fail("local SQLite touched"))
        assert kanban.kanban_command(ns_wait) == 0
        assert "status=done ready=True" in capsys.readouterr().out
    finally:
        srv.shutdown()
        srv.server_close()


def test_aurora_env_file_enables_and_authenticates_kanban_tools(monkeypatch, tmp_path) -> None:
    """`aurora-cp.env`-only config enables `aurora_tools_enabled` and authenticates `try_tool_dispatch`."""
    from hermes_cli import aurora_kanban, control_plane, kanban_aurora_tools

    seen_auth: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            raw = json.dumps({"cards": [{"id": "t_env1", "title": "Env card", "status": "todo"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        (tmp_path / "aurora-cp.env").write_text(
            f"HERMES_AURORA_KANBAN=1\nHERMES_AURORA_CP_URL={url}\nHERMES_CP_API_TOKEN=env-secret-tok\n",
            encoding="utf-8",
        )
        for key in (
            "HERMES_AURORA_KANBAN",
            "HERMES_AURORA_PRIMARY",
            "HERMES_AURORA_CP_URL",
            "HERMES_CONTROL_PLANE_URL",
            "HERMES_CP_API_TOKEN",
            "HERMES_AURORA_CP_TOKEN",
            "HERMES_CONTROL_PLANE_TOKEN",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(control_plane, "_section", lambda config: {})
        aurora_kanban._ENV_FILE_CACHE.clear()

        assert kanban_aurora_tools.aurora_tools_enabled() is True
        raw_out = kanban_aurora_tools.try_tool_dispatch("kanban_list", {})
        assert raw_out is not None
        out = json.loads(raw_out)
        assert out["ok"] is True
        assert seen_auth == ["Bearer env-secret-tok"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_try_cli_dispatch_uses_config_yaml_control_plane_url_and_token(monkeypatch, capsys) -> None:
    """`try_cli_dispatch` forwards `config.yaml`'s `control_plane.url` and `token_env`."""
    from hermes_cli import aurora_kanban_dispatch, control_plane

    seen_auth: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            raw = json.dumps({"card": {"id": "t_cfg1", "status": "done", "title": "Cfg"}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        for key in (
            "HERMES_AURORA_KANBAN",
            "HERMES_AURORA_PRIMARY",
            "HERMES_AURORA_CP_URL",
            "HERMES_CONTROL_PLANE_URL",
            "HERMES_CP_API_TOKEN",
            "HERMES_AURORA_CP_TOKEN",
            "HERMES_CONTROL_PLANE_TOKEN",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CUSTOM_CP_TOKEN", "cfg-secret-tok")
        monkeypatch.setattr(
            control_plane,
            "_section",
            lambda config: {"url": url, "token_env": "CUSTOM_CP_TOKEN"},
        )
        ns = argparse.Namespace(kind="task", target="t_cfg1", until="done", since=None, json=False)
        rc = aurora_kanban_dispatch.try_cli_dispatch("wait-check", ns)
        assert rc == 0
        assert "status=done ready=True" in capsys.readouterr().out
        assert seen_auth == ["Bearer cfg-secret-tok"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_hermes_home_for_pid_respects_custom_argv_reader_and_resolve_owner_catches_cp_error(monkeypatch, tmp_path) -> None:
    """`_hermes_home_for_pid` honors `argv_reader`, and `_resolve_create_owning_session` catches `ControlPlaneError`."""
    from hermes_cli import aurora_kanban, dashboard_procs
    from hermes_cli.control_plane import ControlPlaneError

    monkeypatch.setattr(dashboard_procs, "_pid_environ", lambda _pid: {"HOME": str(tmp_path)})
    resolved = dashboard_procs._hermes_home_for_pid(
        12345,
        require_launch_identity=True,
        argv_reader=lambda _pid: ["hermes", "--profile", "work", "gateway"],
    )
    assert resolved == str(tmp_path / ".hermes" / "profiles" / "work")

    class _FailingClient:
        def get_card(self, _tid: str):
            raise ControlPlaneError("not found", status=404)

    sid = aurora_kanban._resolve_create_owning_session(
        explicit_sid=None,
        default_tid="t_missing",
        client=_FailingClient(),
        src_env={"HERMES_SESSION_ID": "local-fallback-sid"},
    )
    assert sid is None
    assert (
        aurora_kanban._resolve_create_owning_session(
            explicit_sid=None,
            default_tid="",
            client=_FailingClient(),
            src_env={"HERMES_SESSION_ID": "local-fallback-sid"},
        )
        == "local-fallback-sid"
    )


def test_aurora_env_shared_cache_and_sessions_token_resolution(monkeypatch, tmp_path) -> None:
    """Shared ``aurora_env`` cache backs ``aurora_kanban`` and ``aurora_sessions``."""
    from hermes_cli import aurora_env, aurora_kanban, aurora_sessions

    assert aurora_kanban._ENV_FILE_CACHE is aurora_env._ENV_FILE_CACHE

    for key in ("HERMES_AURORA_CP_URL", "HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:18780")
    (tmp_path / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=shared-tok\n", encoding="utf-8")
    aurora_env._ENV_FILE_CACHE.clear()

    assert aurora_kanban.control_plane_token() == "shared-tok"
    assert aurora_sessions._aurora_cp_token() == "shared-tok"


def test_kanban_cli_no_silent_retry_fallback_on_error_or_missing_args(monkeypatch, capsys) -> None:
    """``kanban_command`` must not silently fall back to a second HTTP call or SQLite on error/missing args."""
    from hermes_cli import aurora_kanban, control_plane, kanban, kanban_db

    calls: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            calls.append(("GET", self.path))
            raw = json.dumps({"error": "missing"}).encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
        monkeypatch.setenv("HERMES_AURORA_CP_URL", url)
        monkeypatch.setattr(kanban_db, "init_db", lambda *a, **k: pytest.fail("local SQLite touched"))
        monkeypatch.setattr(
            control_plane.ControlPlaneClient,
            "__init__",
            lambda *_a, **_k: pytest.fail("ControlPlaneClient fallback invoked"),
        )

        # 1. Missing required args returns exit 2 without touching HTTP or falling back.
        rc_missing = kanban.kanban_command(argparse.Namespace(kanban_action="show", task_id="", json=False))
        assert rc_missing == 2
        assert calls == []
        assert "task_id is required" in capsys.readouterr().err

        # 2. HTTP 404 returns exit 1 after exactly one HTTP call (no silent retry fallback).
        rc_err = kanban.kanban_command(argparse.Namespace(kanban_action="show", task_id="t_missing", json=False))
        assert rc_err == 1
        assert calls == [("GET", "/v1/cards/t_missing")]
        assert "HTTP 404" in capsys.readouterr().err
        aurora_kanban.invalidate_kanban_cache()
    finally:
        srv.shutdown()
        srv.server_close()


def test_kanban_db_dispatch_pid_alive_delegates_to_subprocess_compat(monkeypatch) -> None:
    """``kanban_db_dispatch._pid_alive`` delegates POSIX zombie checks to ``_subprocess_compat.posix_is_zombie``."""
    from hermes_cli import _subprocess_compat, kanban_db, kanban_db_dispatch

    monkeypatch.setattr("gateway.status._pid_exists", lambda _pid: True)
    monkeypatch.setattr(kanban_db, "_IS_WINDOWS", False)
    seen: list[int] = []

    def fake_zombie(pid: int) -> bool:
        seen.append(pid)
        return pid == 4242

    monkeypatch.setattr(_subprocess_compat, "posix_is_zombie", fake_zombie)
    assert kanban_db_dispatch._pid_alive(4242) is False
    assert kanban_db_dispatch._pid_alive(4243) is True
    assert seen == [4242, 4243]
