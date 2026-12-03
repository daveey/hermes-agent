"""Read-only smoke: python scripts/ci/smoke_aurora_tools.py.

Requires inherited worker URL/token aliases and HERMES_CONTROL_PLANE_CARD_ID.
Only GET requests are permitted; any SQLite connection or kanban.db fails.
Run separately from pytest, whose hermetic fixtures deliberately scrub tokens.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main() -> None:
    from hermes_cli import control_plane
    from tools import kanban_tools
    from tools.registry import registry

    assert kanban_tools._TOOLS
    url = control_plane.configured_url()
    token = control_plane.configured_token()
    card_id = os.environ.get("HERMES_CONTROL_PLANE_CARD_ID")
    assert url and token and card_id, "requires live URL, API token, and assigned card"
    original_open = urllib.request.urlopen
    requests: list[str] = []

    def forbidden_sqlite(*args, **kwargs):
        raise AssertionError("Aurora smoke attempted a local SQLite connection")

    def get_only(request, *args, **kwargs):
        assert request.get_method() == "GET", "live smoke must never mutate Aurora"
        requests.append(request.full_url)
        return original_open(request, *args, **kwargs)

    with tempfile.TemporaryDirectory(prefix="aurora-tools-smoke-") as temp:
        with patch.dict(os.environ), patch.object(sqlite3, "connect", forbidden_sqlite), \
                patch.object(urllib.request, "urlopen", get_only):
            os.environ.update(HERMES_HOME=temp, HERMES_KANBAN_HOME=temp,
                              HERMES_AURORA_CP_URL=url, HERMES_CP_API_TOKEN=token)
            for key in ("HERMES_CONTROL_PLANE_URL", "HERMES_CONTROL_PLANE_TOKEN", "HERMES_AURORA_CP_TOKEN"):
                os.environ.pop(key, None)
            shown = json.loads(registry.dispatch("kanban_show", {"task_id": card_id}))
            assert shown["ok"] and shown["source"] == "aurora", shown
            assert shown["task"]["id"] == card_id

            # List is an operator tool; remove worker identity, not Aurora routing.
            for key in ("HERMES_KANBAN_TASK", "HERMES_CONTROL_PLANE_CARD_ID",
                        "HERMES_CONTROL_PLANE_RUN_ID", "HERMES_CONTROL_PLANE_LEASE_TOKEN"):
                os.environ.pop(key, None)
            listed = json.loads(registry.dispatch("kanban_list", {"limit": 2}))
            assert listed["ok"] and listed["source"] == "aurora", listed
            assert listed["count"] == len(listed["tasks"])
            assert len(requests) == 2
            assert not list(Path(temp).rglob("kanban.db"))
    print(json.dumps({"ok": True, "card_id": card_id, "get_requests": len(requests),
                      "sqlite_connections": 0, "kanban_db_files": 0}))


if __name__ == "__main__":
    main()
