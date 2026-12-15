"""Typed intake wire contract, duplicate guidance and coalescing receipts."""
import argparse
import json
from unittest.mock import Mock

import pytest

from hermes_cli import aurora_kanban as ak, aurora_kanban_dispatch as dispatch
from hermes_cli import kanban_aurora_tools as tools
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError
from hermes_cli.kanban_parser import build_parser
from tools.kanban_tools_schemas import KANBAN_CREATE_SCHEMA


@pytest.fixture
def client(monkeypatch):
    cli = ControlPlaneClient("http://127.0.0.1:12345", env={})
    cli._call = Mock(return_value={"created": False, "card": {
        "id": "t_12345678", "title": "Existing subject", "status": "running"}})
    monkeypatch.setattr(ak, "_resolve_create_owning_session", lambda *a, **kw: None)
    return cli


def test_schedule_wire_payload_and_coalescing(client):
    result = client.schedule_card(lane="hermes", card_kind="code", title="Fix", body="Details",
                                 repo="owner/repo", touch_paths=["src/a.py"],
                                 confirm_distinct_from=["t_87654321"], coalesce_comment="New context")
    assert result["created"] is False
    client._call.assert_called_once_with("POST", "/v1/intake/cards", body={
        "lane": "hermes", "card_kind": "code", "title": "Fix", "body": "Details",
        "repo": "owner/repo", "touch_paths": ["src/a.py"], "priority": 500,
        "depends_on": [], "created_by": "agent", "idempotency_key": None,
        "confirm_distinct_from": ["t_87654321"], "coalesce_comment": "New context"})


@pytest.mark.parametrize("url,status,fallback", [
    ("http://127.0.0.1:1", 404, True), ("http://localhost:1", 405, True),
    ("https://cp.example", 404, False), ("http://127.0.0.1:1", 409, False),
    ("http://127.0.0.1:1", 422, False), ("http://127.0.0.1:1", 503, False),
])
def test_only_old_local_stubs_fall_back(url, status, fallback):
    cli = ControlPlaneClient(url, env={})
    cli._call = Mock(side_effect=[ControlPlaneError("refused", status=status), {"card": {"id": "t_12345678"}}])
    if fallback:
        cli.schedule_card(lane="hermes", card_kind="ops", title="Task")
        assert cli._call.call_args.args == ("POST", "/v1/cards")
    else:
        with pytest.raises(ControlPlaneError):
            cli.schedule_card(lane="hermes", card_kind="ops", title="Task")
        assert cli._call.call_count == 1


@pytest.mark.parametrize("paths", [[], ["src/"], ["*.py"], ["../a.py"], ["/a.py"], ["a.py"] * 6])
def test_code_intake_requires_bounded_leaf_paths(client, paths):
    with pytest.raises(ValueError):
        client.schedule_card(lane="hermes", card_kind="code", title="Fix", repo="o/r", touch_paths=paths)
    client._call.assert_not_called()


def parse(*args):
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers())
    return parser.parse_args(["kanban", "create", "Fix", "--lane", "hermes", *args])


def test_cli_flags_preserve_distinct_and_coalesced_receipt(client, capsys):
    args = parse("--kind", "code", "--repo", "o/r", "--touch-path", "a.py",
                 "--confirm-distinct-from", "t_87654321,t_11223344", "--coalesce-comment", "Details")
    assert dispatch._cli_create(args, client, True) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["created"] is False
    assert result["id"] == "t_12345678"
    sent = client._call.call_args.kwargs["body"]
    assert sent["confirm_distinct_from"] == ["t_87654321", "t_11223344"]
    assert sent["coalesce_comment"] == "Details"
    assert sent["touch_paths"] == ["a.py"]
    assert "human_approved" not in sent
    assert "model_override" not in sent


def tool_create(client, **args):
    return json.loads(tools.try_tool_dispatch("kanban_create", {
        "title": "Fix", "lane": "hermes", "card_kind": "code", "repo": "o/r",
        "touch_paths": ["a.py"], **args}, client=client, env={"HERMES_AURORA_KANBAN": "1"}))


def test_tool_preserves_coalescing_and_distinct(client):
    result = tool_create(client, confirm_distinct_from=["t_87654321"], coalesce_comment="Details")
    assert result["created"] is False
    assert result["task_id"] == "t_12345678"
    assert client._call.call_args.kwargs["body"]["confirm_distinct_from"] == ["t_87654321"]


def test_duplicate_conflict_guidance_in_tool_and_cli(client, capsys):
    detail = {"detail": {"code": "duplicate_open_card_candidate", "candidates": [
        {"id": "t_12345678", "status": "running", "title": "Existing subject",
         "branch_name": "wt/existing", "touch_paths": ["a.py"]},
        {"id": "t_87654321", "status": "ready", "title": "Other subject",
         "branch_name": "wt/other", "touch_paths": ["b.py"]}]}}
    client._call.side_effect = ControlPlaneError("truncated raw error", status=409, detail=detail)
    result = tool_create(client)
    assert result["ok"] is False
    error = result["error"]
    for value in ("t_12345678", "running", "Existing subject", "wt/existing", "a.py",
                  "t_87654321", "ready", "Other subject", "wt/other", "b.py",
                  "kanban comment", "--confirm-distinct-from"):
        assert value in error
    with pytest.raises(ControlPlaneError) as caught:
        dispatch._cli_create(parse("--kind", "code", "--repo", "o/r", "--touch-path", "a.py"), client, False)
    assert str(caught.value) == error


@pytest.mark.parametrize("flags", [("--goal",), ("--goal-max-turns", "2")])
def test_typed_cli_refuses_goal_execution_overrides(client, capsys, flags):
    args = parse("--kind", "code", "--repo", "o/r", "--touch-path", "a.py", *flags)
    assert dispatch._cli_create(args, client, False) != 0
    assert "does not accept goal" in capsys.readouterr().err
    client._call.assert_not_called()


def test_typed_cli_keeps_mandatory_placement_on_corrected_retry(client, capsys):
    flags = ("--kind", "code", "--repo", "o/r", "--touch-path", "a.py", "--runs-on", "macos")
    with pytest.raises(ValueError, match="model_override"):
        ak.create_card_from_fields(title="Fix", lane="hermes", card_kind="code", repo="o/r",
                                  touch_paths=["a.py"], runs_on=["macos"], model_override="legacy", client=client)
    client._call.assert_not_called()
    assert dispatch._cli_create(parse(*flags), client, True) == 0
    sent = client._call.call_args.kwargs["body"]
    assert sent["required_capabilities"] == ["macos"]
    assert client._call.call_args.args == ("POST", "/v1/intake/cards")


def test_schema_allows_unassigned_intake():
    parameters = KANBAN_CREATE_SCHEMA["parameters"]
    assert "assignee" not in parameters["required"]
    props = parameters["properties"]
    assert {"card_kind", "repo", "touch_paths", "confirm_distinct_from"} <= props.keys()
    assert not {"model_override", "provider_override"} & props.keys()
    assert "running" not in props["initial_status"]["enum"]
