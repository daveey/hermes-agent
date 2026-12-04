"""Configured tool requirements and placement survive the Aurora adapter independently."""

from __future__ import annotations

import copy
import json

import pytest

from hermes_cli import aurora_kanban as ak
from hermes_cli import kanban_aurora_tools as tools
from hermes_cli.aurora_kanban_dispatch import try_cli_dispatch
from tests.hermes_cli import test_aurora_control_plane as helpers


aurora = helpers.aurora


@pytest.fixture(autouse=True)
def isolated_context(monkeypatch):
    monkeypatch.setenv("HERMES_AURORA_KANBAN", "1")
    for key in ("HERMES_CONTROL_PLANE_CARD_ID", "HERMES_KANBAN_TASK", "HERMES_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)


def test_landing_generator_argv_creation_and_http_readback(aurora, capsys):
    # The generic argv shape emitted by bb_landing_card.create_argv; no live PR or account data.
    args = helpers._parse([
        "create", "Land example/repo PR #7", "--body", "Synthetic landing",
        "--assignee", "default", "--runs-on", "capability:hub-write",
        "--idempotency-key", "landing:7:synthetic", "--json", "--requires", "terminal",
    ])
    cli = ak.AuroraKanbanClient(aurora.url)
    assert try_cli_dispatch("create", args, client=cli) == 0
    created = json.loads(capsys.readouterr().out)
    cid = created["id"]
    assert aurora.cards[cid]["required_capabilities"] == ["capability:hub-write", "capability:terminal"]
    assert created["task"]["runs_on"] == ["capability:hub-write"]
    assert created["task"]["requires"] == ["terminal"]
    detail = ak.get_card_detail(cid, client=cli)
    assert detail["task"]["requires"] == ["terminal"]
    assert detail["task"]["runs_on"] == ["capability:hub-write"]
    assert cli.get_card(cid)["card"]["required_capabilities"] == ["capability:hub-write", "capability:terminal"]


@pytest.mark.parametrize("placement,requirements,expected", [
    (None, ["terminal"], ["capability:terminal"]),
    (["linux"], [], ["linux"]),
    (["capability:terminal"], ["terminal", "terminal", "capability:terminal"], ["capability:terminal"]),
])
def test_tool_create_uses_same_contract(aurora, placement, requirements, expected):
    cli = ak.AuroraKanbanClient(aurora.url)
    result = json.loads(tools._tool_create(
        {"title": "Synthetic", "runs_on": placement, "requires": requirements},
        cli=cli, default_tid="", actor="test", env={},
    ))
    card = aurora.cards[result["task_id"]]
    assert card["required_capabilities"] == expected
    translated = ak.translate_card(card)
    assert translated["requires"] == list(dict.fromkeys(requirements))
    assert translated["runs_on"] == (placement or [])


def test_native_card_does_not_claim_tool_provenance():
    card = {"id": "t_native", "required_capabilities": ["capability:hub-write", "capability:terminal"]}
    task = ak.translate_card(card)
    assert task["requires"] == []
    assert task["runs_on"] == card["required_capabilities"]


class _StoredClient(ak.AuroraKanbanClient):
    def __init__(self, card):
        self.card = copy.deepcopy(card)
        self.patches = []
        self.reads = 0

    def get_card(self, cid):
        assert cid == self.card["id"]
        self.reads += 1
        return {"card": copy.deepcopy(self.card)}

    def update_card(self, cid, body):
        assert cid == self.card["id"]
        assert body.get("expected_version", self.card["version"]) == self.card["version"]
        self.patches.append(copy.deepcopy(body))
        self.card.update({k: v for k, v in body.items() if k not in ("metadata", "actor", "expected_version")})
        self.card.setdefault("metadata", {}).update(body.get("metadata", {}))
        self.card["version"] += 1
        return {"card": copy.deepcopy(self.card)}


def test_existing_landing_can_add_terminal_without_losing_placement():
    cli = _StoredClient({"id": "t_existing", "version": 3,
                         "required_capabilities": ["capability:hub-write"], "metadata": {"other": True}})
    result = ak.patch_card("t_existing", {"requires": ["terminal"]}, client=cli)
    assert cli.patches[0]["expected_version"] == 3
    assert cli.card["required_capabilities"] == ["capability:hub-write", "capability:terminal"]
    assert cli.card["metadata"]["other"] is True
    assert result["task"]["requires"] == ["terminal"]
    assert result["task"]["runs_on"] == ["capability:hub-write"]
    result = ak.patch_card("t_existing", {"runs_on": ["macos"]}, client=cli)
    assert cli.card["required_capabilities"] == ["macos", "capability:terminal"]
    assert result["task"]["requires"] == ["terminal"]
    result = ak.patch_card("t_existing", {"requires": []}, client=cli)
    assert cli.card["required_capabilities"] == ["macos"]
    assert result["task"]["requires"] == []


def test_canonical_update_invalidates_removed_requirement_but_keeps_new_labels():
    cli = _StoredClient({"id": "t_existing", "version": 3,
                         "required_capabilities": ["capability:terminal"],
                         "metadata": {"kanban_requirements": {"requires": ["terminal"], "runs_on": []}}})
    result = ak.patch_card("t_existing", {"required_capabilities": ["linux"]}, client=cli)
    assert cli.reads == 0
    assert cli.card["metadata"]["kanban_requirements"] == {"requires": [], "runs_on": ["linux"]}
    assert result["task"]["requires"] == []
    assert result["task"]["runs_on"] == ["linux"]


def test_simultaneous_update_retains_explicit_overlap_and_metadata():
    cli = _StoredClient({"id": "t_existing", "version": 3, "required_capabilities": [], "metadata": {}})
    result = ak.patch_card("t_existing", {"runs_on": ["capability:terminal"], "requires": ["terminal"],
                                          "metadata": {"custom": 1}}, client=cli)
    assert result["task"]["runs_on"] == ["capability:terminal"]
    assert result["task"]["requires"] == ["terminal"]
    assert cli.card["metadata"]["custom"] == 1


def test_cli_edit_and_move_preserve_the_other_requirement_class(capsys):
    cli = _StoredClient({"id": "t_existing", "version": 3,
                         "required_capabilities": ["capability:hub-write"], "metadata": {}})
    assert try_cli_dispatch("edit", helpers._parse(["edit", "t_existing", "--requires", "terminal"]), client=cli) == 0
    capsys.readouterr()
    assert cli.card["required_capabilities"] == ["capability:hub-write", "capability:terminal"]
    assert try_cli_dispatch("move", helpers._parse(["move", "t_existing", "--runs-on", "linux"]), client=cli) == 0
    assert cli.card["required_capabilities"] == ["linux", "capability:terminal"]


@pytest.mark.parametrize("metadata", [None, [1], {"kanban_requirements": "terminal"}])
def test_unstamped_metadata_does_not_invent_tool_requirements(metadata):
    task = ak.translate_card({"id": "t_legacy", "required_capabilities": ["linux"], "metadata": metadata})
    assert task["runs_on"] == ["linux"]
    assert task["requires"] == []


def test_direct_create_combines_native_labels_and_explicit_inputs(aurora):
    cli = ak.AuroraKanbanClient(aurora.url)
    result = ak.create_card_from_fields(title="Synthetic", required_capabilities=["linux"],
                                        runs_on=["capability:hub-write"], requires=["terminal"], client=cli)
    assert result["card"]["required_capabilities"] == ["linux", "capability:hub-write", "capability:terminal"]
    assert result["task"]["requires"] == ["terminal"]
    assert result["task"]["runs_on"] == ["linux", "capability:hub-write"]


@pytest.mark.parametrize("fields,caps,tools", [
    ({"runs_on": ["linux"]}, ["linux"], []),
    ({"requires": ["terminal"]}, ["capability:terminal"], ["terminal"]),
    ({"required_capabilities": ["linux"]}, ["linux"], []),
])
def test_direct_creation_single_input_classes(aurora, fields, caps, tools):
    result = ak.create_card_from_fields(title="Synthetic", client=ak.AuroraKanbanClient(aurora.url), **fields)
    assert result["card"]["required_capabilities"] == caps
    assert result["task"]["requires"] == tools
    stamp = result["card"]["metadata"].get("kanban_requirements")
    if "required_capabilities" in fields:
        assert stamp is None
    else:
        assert stamp == {"requires": tools, "runs_on": fields.get("runs_on", [])}


def test_requirement_edit_refuses_a_concurrent_version_change():
    class ConcurrentClient(_StoredClient):
        def get_card(self, cid):
            observed = super().get_card(cid)
            self.card["version"] += 1
            return observed

    cli = ConcurrentClient({"id": "t_existing", "version": 3,
                            "required_capabilities": ["linux"], "metadata": {}})
    with pytest.raises(AssertionError):
        ak.patch_card("t_existing", {"requires": ["terminal"]}, client=cli)
    assert cli.patches == []
    assert cli.card["required_capabilities"] == ["linux"]


def test_stale_provenance_is_filtered_and_server_added_labels_are_retained():
    card = {"id": "t_stamped", "required_capabilities": ["linux", "capability:hub-write"],
            "metadata": {"kanban_requirements": {"requires": ["terminal"], "runs_on": []}}}
    task = ak.translate_card(card)
    assert task["requires"] == []
    assert task["runs_on"] == ["linux", "capability:hub-write"]


def test_native_card_without_capabilities_is_valid():
    task = ak.translate_card({"id": "t_empty"})
    assert task["requires"] == []
    assert task["runs_on"] == []


def test_unrelated_edit_does_not_read_or_rewrite_requirements():
    cli = _StoredClient({"id": "t_existing", "version": 3,
                         "required_capabilities": ["linux"], "metadata": {}})
    ak.patch_card("t_existing", {"title": "Renamed"}, client=cli)
    assert cli.reads == 0
    assert cli.patches == [{"actor": "user", "title": "Renamed"}]
    assert cli.card["required_capabilities"] == ["linux"]
