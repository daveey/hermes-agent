from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent.model_routing import ModelRoutingError
from agent.model_routing_state import RoutingState


class _InMemoryRoutingCP:
    """Minimal HTTP server implementing the exact /v1/stores/model-routing/* contract."""

    def __init__(self):
        self.aliases: dict[tuple[str, str], str] = {}
        self.routes: dict[tuple[str, str, str], dict] = {}
        self.counters: dict[tuple[str, str], int] = {}
        self.fences: dict[tuple[str, str, str], str] = {}
        self.requests: list[tuple[str, dict]] = []

    def handle(self, path: str, body: dict) -> tuple[int, dict]:
        self.requests.append((path, body))
        ns = body.get("namespace", "default")
        if path == "/v1/stores/model-routing/peek":
            root = self.aliases.get((ns, body["session"]))
            if root is None:
                return 200, {"metadata": None}
            return 200, {"metadata": self.routes.get((ns, root, body["level"]))}

        if path == "/v1/stores/model-routing/link":
            proot = self.aliases.get((ns, body["parent"]))
            if proot is None:
                return 404, {"detail": "Compression routing lineage has no allocated parent"}
            existing = self.aliases.get((ns, body["session"]))
            if existing is not None and existing != proot:
                return 409, {"detail": "Compression routing lineage conflicts with an independent session"}
            self.aliases[(ns, body["session"])] = proot
            return 200, {"root": proot}

        if path == "/v1/stores/model-routing/allocate":
            sess = body["session_id"]
            parent = body.get("parent_session_id")
            level = body["level"]
            dry_run = bool(body.get("dry_run"))
            root = self.aliases.get((ns, sess))
            created_alias = False
            if root is None:
                root = self.aliases.get((ns, parent), parent) if parent else sess
                created_alias = True
                if not dry_run:
                    if parent:
                        self.aliases.setdefault((ns, parent), root)
                    self.aliases[(ns, sess)] = root
            previous = self.routes.get((ns, root, level))
            replace = body.get("replace", False)
            excluded = {(p, m) for p, m in body.get("excluded", [])}
            cands = body["candidates"]
            if previous and not replace:
                ident = (previous["selected_provider"], previous["selected_model"])
                reusable = any(
                    (c["provider"], c["model"]) == ident and c["billing"] == previous["billing_group"]
                    for c in cands
                ) and ident not in excluded
                if reusable:
                    return 200, {
                        "metadata": previous,
                        "changed": created_alias,
                        "root": root,
                        "pool": None,
                        "expected_position": None,
                        "new_position": None,
                        "fence": None,
                        "had_existing_route": True,
                        "prev_metadata": previous,
                    }
                if previous.get("exact_pin") or body.get("exact_pin"):
                    return 409, {"detail": "Exact pinned route cannot fail over"}
            if not cands:
                return 422, {"detail": f"No eligible {level} routes under billing/capability policy"}
            pool = f"pool:{level}"
            pos = self.counters.get((ns, pool), 0)
            chosen = cands[pos % len(cands)]
            meta = {
                "requested_class": level,
                "policy_version": body["version"],
                "selected_provider": chosen["provider"],
                "selected_model": chosen["model"],
                "billing_group": chosen["billing"],
                "reason": "explicit-switch" if replace else ("same-class-failover" if previous else "allocation"),
                "pin_source": "explicit" if replace else "default",
            }
            if body.get("exact_pin"):
                meta["exact_pin"] = True
            if not dry_run:
                self.counters[(ns, pool)] = pos + 1
                self.routes[(ns, root, level)] = meta
            return 200, {
                "metadata": meta,
                "changed": True,
                "root": root,
                "pool": pool,
                "expected_position": pos,
                "new_position": pos + 1,
                "fence": replace if isinstance(replace, str) else None,
                "had_existing_route": previous is not None,
                "prev_metadata": previous,
            }

        if path == "/v1/stores/model-routing/commit":
            if body.get("parent_session_id"):
                self.aliases.setdefault((ns, body["parent_session_id"]), body["root"])
            self.aliases[(ns, body["session_id"])] = body["root"]
            if body.get("pool") is not None:
                self.counters[(ns, body["pool"])] = self.counters.get((ns, body["pool"]), 0) + 1
                self.routes[(ns, body["root"], body["level"])] = body["metadata"]
            return 200, {"ok": True, "metadata": body["metadata"]}

        return 404, {"detail": "not found"}


@pytest.fixture
def cp_server():
    cp = _InMemoryRoutingCP()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            status, payload = cp.handle(self.path, body)
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", cp
    finally:
        server.shutdown()
        server.server_close()


def test_aurora_routing_state_never_creates_sqlite_and_rolls_back_prepare(tmp_path: Path, monkeypatch, cp_server):
    base_url, cp = cp_server
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", base_url)
    monkeypatch.setenv("HERMES_AURORA_STORE_NAMESPACE", "unit_ns")

    sqlite_path = tmp_path / "never_created" / "model-routing.sqlite3"
    state = RoutingState(sqlite_path)
    candidates = [
        {"provider": "anthropic", "model": "claude-opus-4", "billing": "subscription", "weight": 1},
        {"provider": "openai", "model": "gpt-5.4", "billing": "subscription", "weight": 1},
    ]

    # Failed prepare() must NOT commit route or advance counter
    def fail_prepare(_meta):
        raise RuntimeError("cred boom")

    with pytest.raises(RuntimeError, match="cred boom"):
        state.allocate("s1", None, "deep", candidates, 1, set(), prepare=fail_prepare)
    assert state.peek("s1", "deep") is None
    assert cp.counters == {}

    # Successful prepare() commits atomically
    seen = []
    meta = state.allocate("s1", None, "deep", candidates, 1, set(), prepare=seen.append)
    assert len(seen) == 1
    assert state.peek("s1", "deep") == meta

    # Link continuation & conflict check
    state.link_continuation("s1_child", "s1")
    assert state.peek("s1_child", "deep") == meta
    with pytest.raises(ModelRoutingError, match="no allocated parent"):
        state.link_continuation("orphan", "missing_parent")

    # Zero SQLite file or parent dir was ever created
    assert not sqlite_path.exists()
    assert not sqlite_path.parent.exists()


def test_pytest_guard_blocks_live_aurora_model_routing(tmp_path: Path, monkeypatch) -> None:
    from agent import model_routing_state as mrs

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/agent/test_model_routing_aurora.py::test_pytest_guard")
    monkeypatch.delenv("HERMES_AURORA_ALLOW_IN_PYTEST", raising=False)
    monkeypatch.delenv("HERMES_AURORA_MODEL_ROUTING", raising=False)
    monkeypatch.delenv("HERMES_AURORA_STORES_FORCE", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")

    # _env_files_allowed_under_pytest blocks empty, tilde "~/.hermes", and Path.home()/.hermes
    default_home = Path.home() / ".hermes"
    assert mrs._env_files_allowed_under_pytest("", default_home) is False
    assert mrs._env_files_allowed_under_pytest("~/.hermes", default_home) is False
    assert mrs._env_files_allowed_under_pytest(str(default_home), default_home) is False
    assert mrs._env_files_allowed_under_pytest(str(tmp_path), default_home) is True

    # Non-forced live CP URL under pytest falls back to local isolated SQLite instead of hitting :8780
    assert mrs._aurora_routing_config(tmp_path / "model-routing.sqlite3") is None

    # Forced mode against live :8780 fails loudly via RoutingState instead of sending HTTP requests
    monkeypatch.setenv("HERMES_AURORA_MODEL_ROUTING", "1")
    state = RoutingState(tmp_path / "forced-routing.sqlite3")
    with pytest.raises(mrs._CPHTTPError, match="Refusing live Aurora Control Plane call"):
        state.peek("s1", "deep")

    # Direct _cp_post against live CP URLs refuses inside pytest
    for bad_url in ("http://127.0.0.1:8780", "http://localhost", "http://100.104.201.88:8780"):
        with pytest.raises(mrs._CPHTTPError, match="Refusing live Aurora Control Plane call"):
            mrs._cp_post(bad_url, "tok", "/v1/stores/routing/peek", {})

    # Ephemeral loopback port is allowed, and HERMES_AURORA_ALLOW_IN_PYTEST=1 opts out
    assert mrs._is_live_control_plane_url("http://127.0.0.1:18780") is False
    monkeypatch.setenv("HERMES_AURORA_ALLOW_IN_PYTEST", "1")
    assert mrs._pytest_live_aurora_blocked() is False
