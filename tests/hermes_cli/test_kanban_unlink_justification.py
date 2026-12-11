"""Explicit CP TouchJustification transport; no real dependency mutations."""
from __future__ import annotations

import argparse
import io
import json
import urllib.error
from unittest.mock import Mock

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import aurora_kanban_dispatch as dispatch
from hermes_cli import kanban_aurora_tools as adapters
from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError
from hermes_cli.kanban_parser import build_parser

EVIDENCE = {
    "justification": "Verified disjoint source ownership and no interface dependency",
    "touch_paths": {"dependent": ["src/a.py"], "prerequisite": ["src/b.py"]},
    "expected_versions": {"dependent": 7, "prerequisite": 12},
}


@pytest.mark.parametrize("client_type", [ControlPlaneClient, ak.AuroraKanbanClient])
@pytest.mark.parametrize("evidence", [{}, EVIDENCE, {"justification": ""}])
def test_delete_request_preserves_explicit_evidence(monkeypatch, client_type, evidence):
    requests = []

    def urlopen(req, **kwargs):
        requests.append(req)
        return io.BytesIO(b'{"removed":true}')

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    client = client_type("http://127.0.0.1:49123")
    client.remove_dependency("dependent", "prerequisite", **evidence)
    req, = requests
    assert req.method == "DELETE"
    assert req.full_url == "http://127.0.0.1:49123/v1/cards/dependent/dependencies/prerequisite"
    assert (json.loads(req.data) if req.data is not None else None) == (evidence or None)


def test_cli_parses_and_forwards_evidence(monkeypatch):
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args([
        "kanban", "unlink", "prerequisite", "dependent",
        "--justification", EVIDENCE["justification"],
        "--touch-paths", json.dumps(EVIDENCE["touch_paths"]),
        "--expected-versions", json.dumps(EVIDENCE["expected_versions"]),
    ])
    client = Mock()
    client.remove_dependency.return_value = {"removed": True}
    assert dispatch._cli_unlink(args, client, True) == 0
    client.remove_dependency.assert_called_once_with("dependent", "prerequisite", **EVIDENCE)
    plain = parser.parse_args(["kanban", "unlink", "prerequisite", "dependent"])
    client.reset_mock()
    assert dispatch._cli_unlink(plain, client, True) == 0
    client.remove_dependency.assert_called_once_with("dependent", "prerequisite")


@pytest.mark.parametrize("client_type", [ControlPlaneClient, ak.AuroraKanbanClient])
def test_cp_422_detail_kept_with_actionable_hint(monkeypatch, client_type):
    def refused(req, **kwargs):
        raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", {},
                                     io.BytesIO(b'{"detail":"nonempty_touch_set_justification_required"}'))

    monkeypatch.setattr("urllib.request.urlopen", refused)
    with pytest.raises(ControlPlaneError) as caught:
        client_type("http://127.0.0.1:49123").remove_dependency("dependent", "prerequisite")
    exc = caught.value
    assert exc.status == 422
    assert "nonempty_touch_set_justification_required" in str(exc)
    assert "--justification" in str(exc)
    assert "--touch-paths" in str(exc)
    assert "--expected-versions" in str(exc)
    assert str(ControlPlaneError("unrelated", status=422, detail="other")) == "unrelated"


def test_registered_tool_forwards_evidence_and_keeps_builder_fence(monkeypatch):
    from tools import kanban_tools as tools
    from tools.registry import registry

    monkeypatch.setattr(adapters, "aurora_tools_enabled", lambda env=None: True)
    monkeypatch.setattr(tools, "_is_restricted_builder_worker_env", lambda: False)
    monkeypatch.setattr(tools, "_reject_delegated_child_mutation", lambda name: None)
    monkeypatch.setattr(tools, "_persisted_identity", lambda: "test")
    monkeypatch.setattr(adapters, "is_restricted_builder_worker_env", lambda env=None: False)
    client = Mock()
    client.remove_dependency.return_value = {"removed": True}
    schema = registry.get_schema("kanban_unlink")
    assert set(EVIDENCE) <= set(schema["parameters"]["properties"])
    args = {"parent_id": "prerequisite", "child_id": "dependent", **EVIDENCE}
    result = json.loads(tools._handle_unlink(args, client=client, env={}))
    assert result["removed"] is True
    client.remove_dependency.assert_called_once_with("dependent", "prerequisite", **EVIDENCE)
    client.reset_mock()
    monkeypatch.setattr(tools, "_is_restricted_builder_worker_env", lambda: True)
    assert json.loads(tools._handle_unlink(args, client=client, env={}))['code'] == 'worker_cannot_mutate_dag'
    client.remove_dependency.assert_not_called()
