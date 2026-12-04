"""Opt-in composition with the real CP router; no live service or PostgreSQL writes.

Set HERMES_TEST_CP_ROOT and HERMES_TEST_CP_PYTHON to a CP checkout and its interpreter.
The router/validator run unmodified; only the database receipt is a deterministic fixture.
The ordinary Aurora suite also freezes the deployed state allowlist for CI.
"""
import json
import os
from pathlib import Path
import subprocess

import pytest

from tests.tui_gateway.test_prompt_submission_aurora import (
    journal as journal,  # noqa: PLC0414 -- pytest fixture reexport
    live as live,  # noqa: PLC0414 -- pytest fixture reexport
    test_aurora_consumed_stop_replays_cold_and_allows_fresh_identity as exercise_stop,
)

_CP_POST = """
import json, sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_control_plane.routes.sessions_extra import router
key, body = json.load(sys.stdin)
class Connection:
    async def fetchval(self, *args):
        return key
    async def fetchrow(self, *args):
        return dict(seq=1, session_id=key, event_type=body['event_kind'],
                    payload=dict(body['metadata'], content=body['content'],
                                 dedupe_key=body['dedupe_key']), created_at=None)
class Database:
    @asynccontextmanager
    async def transaction(self):
        yield Connection()
app = FastAPI()
app.state.db = Database()
app.state.bus = SimpleNamespace(notify=lambda: None)
app.include_router(router)
with TestClient(app) as client:
    response = client.post('/v1/sessions/' + key + '/events', json=body)
print(json.dumps(dict(status=response.status_code, body=response.json())))
"""


@pytest.mark.parametrize("forwarded", [False, True])
def test_stop_through_real_cp_post_validator(live, journal, monkeypatch, forwarded):
    root, python = os.environ.get("HERMES_TEST_CP_ROOT"), os.environ.get("HERMES_TEST_CP_PYTHON")
    if not root or not python:
        pytest.skip("opt-in real CP checkout/interpreter required")
    assert Path(root, "hermes_control_plane/routes/sessions_extra.py").is_file()
    original = journal.transport.request
    posts = []

    def post(body):
        result = subprocess.run(
            [python, "-I", "-c", _CP_POST, root],
            input=json.dumps([live[1], body]), text=True, capture_output=True, timeout=30,
            check=True)
        return json.loads(result.stdout)

    # The real validator must still reject unsupported states, before the DB fixture.
    malformed = post(dict(profile_name="default", event_kind="prompt.submission", content="",
                          metadata={"state": "not-a-state"}, dedupe_key="malformed"))
    assert malformed["status"] == 422, malformed

    def validated(method, path, **kwargs):
        if method == "POST":
            response = post(kwargs["body"])
            posts.append(response)
            assert response["status"] == 200, response
        return original(method, path, **kwargs)

    monkeypatch.setattr(journal.transport, "request", validated)
    exercise_stop(live, journal, monkeypatch, forwarded)
    assert len(posts) >= 4  # reservation, stop settlement, fresh reservation/admission
