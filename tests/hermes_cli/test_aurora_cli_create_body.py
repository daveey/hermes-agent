"""``hermes kanban create`` on Aurora honours ``--body-file`` and prints the card id at top level.

hermes-hub's ``create-task`` runs ``hermes kanban create ... --body-file - --json`` and reads the new card's
``id`` from that JSON. On Aurora both were lost: the body came out empty and the receipt had no task id, so
callers (the worker scaler's courier) never saw delivery and retried the same request id forever.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_kanban_dispatch import try_cli_dispatch


class _CreateClient(ak.AuroraKanbanClient):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:8780")
        self.posted: list[dict[str, Any]] = []

    def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
        if method == "POST" and path == "/v1/cards":
            self.posted.append(dict(body))
            return {"created": True, "card": {"id": "t_0123456789abcdef", "title": body["title"],
                                              "body": body["body"], "status": "ready"}}
        raise ak.AuroraKanbanError(404, f"HTTP 404 {method} {path}")


def _args(**kw):
    base = dict(title="T", body=None, body_file=None, board=None, tenant=None, status=None, initial_status=None,
                triage=False, priority=900, runs_on=None, requires=None, parent=None, parents=None, skills=None,
                skill=None, workspace_kind=None, workspace=None, session_id="sess_x", created_by="hub:gw:hub",
                assignee="default", model_override=None, model=None, provider_override=None, provider=None,
                reasoning_effort=None, branch=None, idempotency_key="k1", json=True)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _aurora(monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    monkeypatch.delenv("HERMES_CONTROL_PLANE_CARD_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)


def test_body_file_stdin_reaches_the_card(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("Observed 2 workers\nline two"))
    cli = _CreateClient()
    assert try_cli_dispatch("create", _args(body_file="-"), client=cli) == 0
    assert cli.posted[0]["body"] == "Observed 2 workers\nline two"
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == "t_0123456789abcdef"
    assert out["card"]["id"] == "t_0123456789abcdef"


def test_body_file_path_reaches_the_card(tmp_path):
    f = tmp_path / "b.md"
    f.write_text("from a file", encoding="utf-8")
    cli = _CreateClient()
    assert try_cli_dispatch("create", _args(body_file=str(f), json=False), client=cli) == 0
    assert cli.posted[0]["body"] == "from a file"


def test_plain_body_still_works():
    cli = _CreateClient()
    assert try_cli_dispatch("create", _args(body="inline"), client=cli) == 0
    assert cli.posted[0]["body"] == "inline"


def test_body_and_body_file_together_are_refused_without_creating(tmp_path, capsys):
    f = tmp_path / "b.md"
    f.write_text("x", encoding="utf-8")
    cli = _CreateClient()
    assert try_cli_dispatch("create", _args(body="a", body_file=str(f)), client=cli) == 2
    assert cli.posted == []
    assert "mutually exclusive" in capsys.readouterr().err


def test_unreadable_body_file_is_refused_without_creating(tmp_path):
    cli = _CreateClient()
    assert try_cli_dispatch("create", _args(body_file=str(tmp_path / "missing.md")), client=cli) == 2
    assert cli.posted == []


class _FailingClient(_CreateClient):
    def _request(self, method: str, path: str, *, query=None, body=None):  # type: ignore[override]
        if method == "POST" and path == "/v1/cards":
            raise ak.AuroraKanbanError(409, "HTTP 409 request_id_conflict")
        return super()._request(method, path, query=query, body=body)


def test_aurora_failure_surfaces_error_instead_of_falling_back(monkeypatch, capsys):
    """Aurora errors must surface to stderr with non-zero exit rather than returning None."""
    from hermes_cli.kanban_cli_body import read_body

    monkeypatch.setattr("sys.stdin", io.StringIO("full body"))
    args = _args(body_file="-")
    assert try_cli_dispatch("create", args, client=_FailingClient()) == 1
    assert "request_id_conflict" in capsys.readouterr().err
    assert read_body(args) == ("full body", None)
