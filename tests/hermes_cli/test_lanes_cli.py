"""Exercise lane policy parsing and Aurora CLI dispatch together."""
import argparse
import json
from unittest.mock import Mock

import pytest

from hermes_cli import aurora_kanban_dispatch, control_plane, kanban_parser


def parse(words):
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers())
    return parser.parse_args(["kanban", "lanes", *words])


@pytest.mark.parametrize("words,method,path", [
    (["describe"], "GET", "/v1/lanes/policy/schema"),
    (["policy", "a"], "GET", "/v1/lanes/a/policy"),
    (["set", "a", "--changes", '{"roles.preset":null}', "--reason", "test", "--dry-run", "--expected-revision", "3"],
     "PATCH", "/v1/lanes/a/policy"),
    (["trigger", "a", "scout", "--idempotency-key", "test"], "POST", "/v1/lanes/a/roles/scout/trigger"),
    (["history", "a"], "GET", "/v1/lanes/a/policy/history"),
])
def test_subcommands(words, method, path, monkeypatch, capsys):
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "http://cp.invalid")
    cp = Mock(base_url="http://cp.invalid", api_token="test")
    cp.request.return_value = {"schema_version": "cli-test", "max_concurrent_runs": None}
    args = parse([*words, "--json"])
    assert aurora_kanban_dispatch.try_cli_dispatch("lanes", args, client=cp) == 0
    assert json.loads(capsys.readouterr().out)["max_concurrent_runs"] is None
    assert cp.request.call_args.args == (method, path)
    if method == "PATCH":
        body = cp.request.call_args.kwargs["body"]
        assert body["dry_run"] is True
        assert body["expected_revision"] == 3
        assert body["actor"].startswith("agent:default:")


@pytest.mark.parametrize("status", [403, 409, 422])
def test_cli_full_errors(status, monkeypatch, capsys):
    monkeypatch.setattr(control_plane, "configured_url", lambda **kw: "http://cp.invalid")
    cp = Mock()
    detail = {"detail": {"error": "test", "policy": "x" * 1500}}
    cp.request.side_effect = control_plane.ControlPlaneError("short", status=status, detail=detail)
    args = parse(["set", "a", "--changes", '{"roles.preset":null}', "--reason", "test", "--expected-revision", "3", "--json"])
    assert aurora_kanban_dispatch.try_cli_dispatch("lanes", args, client=cp) == 1
    assert json.loads(capsys.readouterr().out)["detail"] == detail


def test_parser_requires_reason_and_preserves_existing_verbs():
    with pytest.raises(SystemExit):
        parse(["set", "a", "--changes", "{}"])
    with pytest.raises(SystemExit):
        parse(["set", "a", "--changes", '{"roles.preset":null}', "--reason", "test"])
    assert parse(["held", "--lane", "a"]).lanes_action == "held"
    assert parse(["show", "--hours", "2"]).hours == 2
