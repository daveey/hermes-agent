"""Aurora control-plane adapter: ``hermes kanban`` over REST, SSE state stream, and no local board.

Runs against a real in-process HTTP mock of Aurora (``/v1/cards``, ``/v1/state``,
``/v1/state/actions``, ``/v1/sessions/{id}/events``).
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from gateway import session_context
from hermes_cli import aurora_kanban, aurora_kanban_dispatch, control_plane, kanban
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError, parse_sse


class _Aurora:
    def __init__(self) -> None:
        self.last_event_ids: list = []
        self.cards = {
            "t_aaa": {"id": "t_aaa", "title": "Ready card", "status": "ready", "priority": 1},
            "t_bbb": {"id": "t_bbb", "title": "Blocked card", "status": "blocked", "priority": 9},
        }
        self.requests: list[tuple[str, str, dict, dict]] = []
        self.version = 1
        self.url = ""


@pytest.fixture
def aurora():
    state = _Aurora()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # quiet
            pass

        def _send(self, code, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _record(self, body=None):
            u = urlparse(self.path)
            state.requests.append((self.command, u.path, {k: v[0] for k, v in parse_qs(u.query).items()},
                                   {"auth": self.headers.get("Authorization"), "body": body}))
            return u

        def do_GET(self):
            u = self._record()
            q = parse_qs(u.query)
            if u.path == "/v1/cards":
                cards = list(state.cards.values())
                if "status" in q:
                    cards = [c for c in cards if c["status"] == q["status"][0]]
                return self._send(200, {"cards": cards})
            if u.path.startswith("/v1/cards/"):
                card = state.cards.get(u.path.rsplit("/", 1)[1])
                # Live Aurora envelope: {"card": {...}, "runs": [...], "comments": [...], ...}
                return (self._send(200, {"card": card, "runs": [], "comments": [], "events": []}) if card
                        else self._send(404, {"error": "not found"}))
            if u.path == "/v1/state/stream":
                # Live Aurora: one ``snapshot`` (the /v1/state body), then ``delta`` frames; id = cursor.
                snap = {"cursor": 1, "computed_at": "t", "sessions": [], "open_cards": [], "lanes": []}
                delta = {"seq": 2, "event_type": "card.updated", "entity_type": "card", "entity_id": "t_aaa",
                         "card_id": "t_aaa", "session_id": "s1", "payload": {"status": "ready"},
                         "card": state.cards["t_aaa"], "session": None, "created_at": "t"}
                frames = (f": hello\n\nid: 1\nevent: snapshot\ndata: {json.dumps(snap)}\n\n"
                          f"id: 2\nevent: delta\ndata: {json.dumps(delta)}\n\n")
                state.last_event_ids.append(self.headers.get("Last-Event-ID"))
                return self._send(200, frames.encode(), "text/event-stream")
            if u.path == "/v1/state":
                # Live Aurora ignores ?stream=sse and always answers the JSON snapshot.
                return self._send(200, {"cursor": state.version, "computed_at": "t", "sessions": [],
                                        "open_cards": list(state.cards.values()), "lanes": []})
            if u.path == "/v1/sessions/s1/events":
                after = int(q.get("after", ["0"])[0])
                events = [{"id": 1, "kind": "status", "card_id": "t_aaa", "status": "done"},
                          {"id": 2, "kind": "comment", "card_id": "t_aaa", "content": "LGTM"}]
                return self._send(200, {"events": [e for e in events if e["id"] > after]})
            self._send(404, {"error": "no route"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            u = self._record(body)
            parts = u.path.strip("/").split("/")
            if u.path == "/v1/cards":
                cid = f"t_new{len(state.cards)}"
                state.cards[cid] = {"id": cid, "status": body.get("status", "todo"), **body}
                return self._send(201, {"card": state.cards[cid], "task": state.cards[cid]})
            if u.path == "/v1/state/actions":
                state.version += 1
                return self._send(200, {"ok": True, "version": state.version})
            if len(parts) == 4 and parts[:2] == ["v1", "cards"] and parts[2] in state.cards:
                if parts[3] == "comments":
                    return self._send(201, {"ok": True})
                state.cards[parts[2]]["status"] = {"archive": "archived", "release": "ready",
                                                    "complete": "done"}.get(parts[3], "ready")
                return self._send(200, {"ok": True})
            self._send(404, {"error": f"unknown card {parts}"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()


def _parse(argv):
    from hermes_cli.kanban_parser import build_parser
    root = argparse.ArgumentParser()
    build_parser(root.add_subparsers(dest="command"))
    return root.parse_args(["kanban", *argv])


def test_url_resolution_env_beats_config_and_unset_means_local():
    assert control_plane.configured_url({}, env={}) == ""
    assert control_plane.configured_url({"control_plane": {"url": "http://cp:8780/"}}, env={}) == "http://cp:8780"
    assert control_plane.configured_url({"control_plane": {"url": "http://cp"}},
                                        env={"HERMES_CONTROL_PLANE_URL": "http://env"}) == "http://env"
    assert control_plane.configured_token({"control_plane": {"token_env": "CP_TOK"}}, env={"CP_TOK": "s"}) == "s"


def test_kanban_cli_routes_to_aurora_and_never_opens_local_board(aurora, monkeypatch, capsys, tmp_path):
    from hermes_cli import kanban, kanban_db
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "sekrit")
    monkeypatch.setattr(kanban_db, "init_db", lambda *a, **k: pytest.fail("local SQLite board touched"))

    assert kanban.kanban_command(_parse(["list", "--json"])) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in listed] == ["t_aaa", "t_bbb"]  # ready sorts before blocked

    assert kanban.kanban_command(_parse(["show", "t_aaa"])) == 0
    shown = capsys.readouterr().out
    assert shown.startswith("t_aaa  [ready]") and "None" not in shown.splitlines()[0]

    assert kanban.kanban_command(_parse(["create", "Thin adapter", "--body", "b", "--priority", "3"])) == 0
    assert "Created t_new2" in capsys.readouterr().out
    assert kanban.kanban_command(_parse(["comment", "t_aaa", "hello", "there"])) == 0
    assert kanban.kanban_command(_parse(["release", "t_bbb", "--note", "operator"])) == 0
    assert kanban.kanban_command(_parse(["archive", "t_aaa"])) == 0
    assert kanban.kanban_command(_parse(["complete", "t_new2", "--result", "ok"])) == 0
    assert aurora.cards["t_bbb"]["status"] == "ready"
    assert aurora.cards["t_aaa"]["status"] == "archived"
    assert aurora.cards["t_new2"]["status"] == "done"

    posts = {(m, p): extra for m, p, _q, extra in aurora.requests if m == "POST"}
    assert posts[("POST", "/v1/cards/t_bbb/release")]["body"]["note"] == "operator"
    assert posts[("POST", "/v1/cards/t_aaa/comments")]["body"]["body"] == "hello there"
    assert posts[("POST", "/v1/cards/t_new2/complete")]["body"]["summary"] == "ok"
    assert {e["auth"] for *_x, e in aurora.requests} == {"Bearer sekrit"}


@pytest.mark.parametrize("flags", [
    [],
    ["--parent", "t_aaa"],
    ["--depends-on", "t_aaa"],
    ["--depends-on", "t_aaa", "--depends-on", "t_bbb"],
    ["--parent", "t_aaa", "--depends-on", "t_bbb", "--parent", "t_aaa"],
])
def test_create_dependency_aliases_share_one_atomic_request(aurora, monkeypatch, capsys, flags):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora.url)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    args = _parse(["create", "Dependency alias", *flags, "--json"])
    expected = flags[1::2]
    assert args.parent == expected
    assert kanban.kanban_command(args) == 0
    created_id = json.loads(capsys.readouterr().out)["id"]
    posts = [(path, extra["body"]) for method, path, _query, extra in aurora.requests
             if method == "POST"]
    creates = [body for path, body in posts if path == "/v1/cards"]
    assert len(creates) == 1
    assert creates[0]["depends_on"] == expected
    assert "parents" not in creates[0]
    assert aurora.cards[created_id]["depends_on"] == expected
    assert not any("dependenc" in path for path, _body in posts)


def test_unsupported_verbs_refuse_instead_of_falling_back(aurora, monkeypatch, capsys):
    from hermes_cli import kanban
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora.url)
    assert kanban.kanban_command(_parse(["dispatch"])) == 2
    assert "not available on the Aurora control plane" in capsys.readouterr().err


def test_aurora_errors_are_reported(aurora, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora.url)
    from hermes_cli import kanban
    assert kanban.kanban_command(_parse(["show", "t_missing"])) == 1
    assert "HTTP 404" in capsys.readouterr().err
    with pytest.raises(ControlPlaneError):
        ControlPlaneClient("http://127.0.0.1:9", timeout=2).list_cards()


def test_release_without_control_plane_is_not_a_local_verb(monkeypatch, capsys):
    from hermes_cli import kanban
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.setattr(control_plane, "configured_url", lambda *a, **k: "")
    assert kanban.kanban_command(_parse(["release", "t_x"])) == 2


def test_state_snapshot_actions_and_sse_stream(aurora):
    cli = ControlPlaneClient(aurora.url)
    assert [c["id"] for c in cli.state()["open_cards"]] == ["t_aaa", "t_bbb"]
    assert cli.state_action("release", "t_bbb", actor="desktop")["version"] == 2
    events = list(cli.stream_state(last_event_id="1"))
    assert [e["event"] for e in events] == ["snapshot", "delta"]
    assert events[0]["id"] == "1" and "open_cards" in events[0]["data"]
    assert events[1]["data"]["event_type"] == "card.updated" and events[1]["data"]["card"]["id"] == "t_aaa"
    assert aurora.last_event_ids == ["1"]
    assert ("GET", "/v1/state/stream") in {(m, p) for m, p, *_ in aurora.requests}
    with pytest.raises(ValueError):
        cli.card_action("t_aaa", "delete")


def test_parse_sse_multiline_and_plain_data():
    out = list(parse_sse(["data: a\n", "data: b\n", "\n", "event: x\n", "data: {\"k\": 1}\n", "\n"]))
    assert out == [{"event": "message", "data": "a\nb"}, {"event": "x", "data": {"k": 1}}]


def test_aurora_kanban_dispatch_handlers_cover_operator_actions():
    assert {"release", "archive"} <= set(aurora_kanban_dispatch._CLI_HANDLERS)
    assert control_plane.OPERATOR_ACTIONS == ("release", "archive")


def test_kanban_aurora_create_maps_owning_session_depends_on_lane_and_runtime(aurora, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_CONTROL_PLANE_URL", aurora.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_TOKEN", "sekrit")
    monkeypatch.delenv("HERMES_AURORA_KANBAN", raising=False)
    monkeypatch.setattr(aurora_kanban, "is_enabled", lambda *a, **k: False)
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)

    # 1. Parent card with real chat owning_session_id propagates owning_session_id, depends_on, lane, tenant, runtime.
    aurora.cards["t_real_parent"] = {
        "id": "t_real_parent",
        "title": "Real chat parent",
        "status": "running",
        "owning_session_id": "local-real-chat-1",
    }
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_real_parent")

    ns = _parse([
        "create",
        "Spawned child",
        "--body",
        "spec",
        "--tenant",
        "babybear",
        "--parent",
        "t_aaa",
        "--max-runtime",
        "30m",
        "--max-retries",
        "4",
    ])
    assert kanban.kanban_command(ns) == 0
    assert "Created t_new" in capsys.readouterr().out

    create_posts = [extra["body"] for m, p, _q, extra in aurora.requests if m == "POST" and p == "/v1/cards"]
    assert len(create_posts) == 1
    first = create_posts[0]
    assert first["owning_session_id"] == "local-real-chat-1"
    assert first["depends_on"] == ["t_aaa"]
    assert "parents" not in first
    assert first["lane"] == "babybear"
    assert first["tenant"] == "babybear"
    assert first["max_runtime_seconds"] == 1800
    assert "max_runtime" not in first
    assert first["max_retries"] == 4
    assert first["status"] == "ready"

    # 2. Parent card on fallback project_inbox_* does NOT forward project_inbox_* OR worker's own HERMES_SESSION_ID;
    #    explicit --board, --runs-on, --project, --workspace, --branch, --completion-contract, --reasoning-effort map cleanly.
    aurora.cards["t_inbox_parent"] = {
        "id": "t_inbox_parent",
        "title": "Inbox fallback parent",
        "status": "running",
        "owning_session_id": "project_inbox_hermes",
    }
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_inbox_parent")
    monkeypatch.setenv("HERMES_SESSION_ID", "local-worker-oneshot-99")
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "local-worker-oneshot-99")

    ns2 = _parse([
        "--board",
        "coglet",
        "create",
        "Cross-lane child",
        "--tenant",
        "softmax",
        "--project",
        "coglet",
        "--runs-on",
        "macos",
        "--workspace",
        "worktree",
        "--branch",
        "feat/x",
        "--completion-contract",
        "pytest passes",
        "--reasoning-effort",
        "high",
        "--parent",
        "t_real_parent",
    ])
    assert kanban.kanban_command(ns2) == 0
    capsys.readouterr()

    create_posts = [extra["body"] for m, p, _q, extra in aurora.requests if m == "POST" and p == "/v1/cards"]
    assert len(create_posts) == 2
    second = create_posts[1]
    assert "owning_session_id" not in second
    assert second["depends_on"] == ["t_real_parent"]
    assert "parents" not in second
    assert second["lane"] == "coglet"
    assert second["tenant"] == "softmax"
    assert second["project_id"] == "coglet"
    assert second["required_capabilities"] == ["macos"]
    assert second["workspace_kind"] == "worktree"
    assert second["branch_name"] == "feat/x"
    assert second["completion_contract"] == "pytest passes"
    assert second["reasoning_effort"] == "high"

    # 3. Interactive session env (HERMES_SESSION_ID) resolves when no active parent card owns the worker.
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.setattr(session_context, "get_session_env", lambda *_a, **_k: "")
    monkeypatch.setenv("HERMES_SESSION_ID", "local-interactive-9")
    ns3 = _parse(["create", "From chat"])
    assert kanban.kanban_command(ns3) == 0
    capsys.readouterr()

    create_posts = [extra["body"] for m, p, _q, extra in aurora.requests if m == "POST" and p == "/v1/cards"]
    assert len(create_posts) == 3
    third = create_posts[2]
    assert third["owning_session_id"] == "local-interactive-9"
    assert third["lane"] == "default"
    assert "tenant" not in third



def test_cli_complete_forwards_summary_note_and_metadata_with_aurora_enabled(aurora, monkeypatch, capsys):
    from types import SimpleNamespace
    from hermes_cli import kanban_db

    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora.url)
    monkeypatch.delenv("HERMES_CONTROL_PLANE_URL", raising=False)
    monkeypatch.setattr(kanban_db, "init_db", lambda *a, **k: pytest.fail("local SQLite board touched"))

    rc = kanban.kanban_command(
        _parse([
            "complete",
            "t_aaa",
            "--summary",
            "Shipped fix",
            "--metadata",
            '{"pr": 42}',
        ])
    )
    assert rc == 0
    assert "Completed t_aaa (aurora)" in capsys.readouterr().out
    assert aurora.cards["t_aaa"]["status"] == "done"

    rc2 = aurora_kanban_dispatch.try_cli_dispatch(
        "complete",
        SimpleNamespace(
            task_ids=["t_bbb"],
            result=None,
            summary=None,
            note="Verified live",
            metadata=None,
            json=True,
        ),
    )
    assert rc2 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert aurora.cards["t_bbb"]["status"] == "done"

    complete_a = [extra["body"] for m, p, _q, extra in aurora.requests if m == "POST" and p == "/v1/cards/t_aaa/complete"]
    assert len(complete_a) == 1
    assert complete_a[0]["summary"] == "Shipped fix"
    assert complete_a[0]["metadata"] == {"pr": 42}

    complete_b = [extra["body"] for m, p, _q, extra in aurora.requests if m == "POST" and p == "/v1/cards/t_bbb/complete"]
    assert len(complete_b) == 1
    assert complete_b[0]["summary"] == "Verified live"
    assert complete_b[0]["note"] == "Verified live"


def test_cli_single_query_goal_loop_routes_via_control_plane_in_aurora_mode(aurora, monkeypatch):
    from hermes_cli import cli_single_query, goals, kanban_db_connect

    aurora.cards["t_goal"] = {
        "id": "t_goal",
        "title": "Aurora Goal",
        "body": "Verify Aurora goal loop",
        "status": "running",
        "current_run_id": "run-goal-1",
        "metadata": {"goal_max_turns": 4},
    }
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", aurora.url)
    monkeypatch.setenv("HERMES_CONTROL_PLANE_CARD_ID", "t_goal")
    monkeypatch.setenv("HERMES_CONTROL_PLANE_RUN_ID", "run-goal-1")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(kanban_db_connect, "connect_closing", lambda *a, **k: pytest.fail("SQLite connect touched"))

    captured: list[dict] = []
    monkeypatch.setattr(goals, "run_kanban_goal_loop", lambda **kw: captured.append(kw) or {"status": "done"})

    cli_single_query._run_kanban_goal_loop_q(
        None,
        first_response="step 1 done",
        run_turn=lambda _prompt: {"final_response": "ok"},
    )
    assert len(captured) == 1
    call = captured[0]
    assert call["task_id"] == "t_goal"
    assert call["max_turns"] == 4
    assert "Aurora Goal" in call["goal_text"]
    assert call["task_status_fn"]() == "running"

    aurora.cards["t_goal"]["current_run_id"] = "run-other"
    assert call["task_status_fn"]() == "superseded"

@pytest.mark.parametrize('bound', ['owner', 'other-session', ''])
def test_mutation_transports_actual_session_separately_from_profile_actor(monkeypatch, bound):
    import io

    captured = []

    def opened(req, **kwargs):
        captured.append(req)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(control_plane.urllib.request, 'urlopen', opened)
    monkeypatch.setattr(session_context, '_session_context_engaged', True)
    monkeypatch.setenv('HERMES_SESSION_ID', 'foreign-ambient-session')
    token = session_context._SESSION_ID.set(bound)
    try:
        client = ControlPlaneClient('http://127.0.0.1:1', token='fixture-token')
        client.request('POST', '/v1/cards/card/archive', body={'actor': 'work-profile'})
    finally:
        session_context._SESSION_ID.reset(token)
    assert captured[0].get_header('X-hermes-session-id') == (bound or None)
    assert json.loads(captured[0].data)['actor'] == 'work-profile'
