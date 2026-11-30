"""Tests for Bug 1A: unconditional human/operator --force override and REST release endpoint."""

from __future__ import annotations

import argparse
import contextlib

from hermes_cli import kanban, kanban_cli_archive, kanban_cli_native, kanban_cli_release, kanban_db as kb
from hermes_cli import kanban_db_connect as kbc, kanban_release
from hermes_cli.kanban_parser import build_parser
from plugins.kanban.dashboard.plugin_api import ReleaseTaskBody, release_task_endpoint


def _build_kanban_parser():
    root = argparse.ArgumentParser()
    sub = root.add_subparsers()
    return build_parser(sub)


def test_parser_accepts_force_on_operator_commands():
    p = _build_kanban_parser()
    for cmd in ("unblock", "promote", "release", "archive"):
        ns = p.parse_args([cmd, "t_1234", "--force"])
        assert getattr(ns, "force", False) is True
    ns_of = p.parse_args(["origin-forward", "--request-file", "/tmp/req.json", "--force"])
    assert getattr(ns_of, "force", False) is True


def test_delegated_child_guard_allows_operator_force_override():
    p = _build_kanban_parser()
    for cmd in ("unblock", "promote", "release", "archive"):
        ns = p.parse_args([cmd, "t_1234", "--force"])
        ns.kanban_action = cmd
        assert kanban._is_delegated_child_cli_mutation(ns) is False
    ns_of = p.parse_args(["origin-forward", "--request-file", "/tmp/req.json", "--force"])
    ns_of.kanban_action = "origin-forward"
    assert kanban._is_delegated_child_cli_mutation(ns_of) is False


def test_offered_release_and_unblock_promote_archive_force_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))

    with contextlib.closing(kbc.connect()) as conn:
        tid = kb.create_task(conn, title="stuck spend card", assignee="worker")
        kb.block_task(
            conn,
            tid,
            reason="budget_decision_unread: waiting",
            kind="capability",
        )
        assert kb.get_task(conn, tid).status == "blocked"

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker_ctx")
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")

    # offered_release returns None when --force is set (does not refuse on native custody / binding)
    assert kanban_cli_native.offered_release(["release", tid, "--force"]) is None

    # cmd_unblock --force clears block/spend hold and lands ready even with HERMES_KANBAN_TASK set
    rc = kanban_cli_release.cmd_unblock(
        argparse.Namespace(task_ids=[tid], reason="operator override", force=True, json=False)
    )
    assert rc == 0
    with contextlib.closing(kbc.connect()) as conn:
        assert kb.get_task(conn, tid).status == "ready"


def test_promote_force_overrides_unsatisfied_parent_in_triage(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    with contextlib.closing(kbc.connect()) as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = kb.create_task(conn, title="triage child", assignee="worker", parents=[parent])
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (child,))

    with contextlib.closing(kbc.connect()) as conn:
        res = kanban_release.release(
            conn, child, note="operator force", writer=kanban_release.human_writer("cli"), force=True
        )
    assert res["ok"] is True
    with contextlib.closing(kbc.connect()) as conn:
        t = kb.get_task(conn, child)
        assert t.status == "ready"


def test_archive_force_overrides_containment_and_missing_yes(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    with contextlib.closing(kbc.connect()) as conn:
        tid = kb.create_task(conn, title="contained card", assignee="worker")

    rc = kanban_cli_archive.cmd_archive(
        argparse.Namespace(
            task_ids=[tid],
            purge_ids=[],
            reason=[],
            yes=False,
            force=True,
            json=False,
            loose=False,
        )
    )
    assert rc == 0
    with contextlib.closing(kbc.connect()) as conn:
        assert kb.get_task(conn, tid).status == "archived"


def test_dashboard_release_endpoint_releases_blocked_card(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    with contextlib.closing(kbc.connect()) as conn:
        tid = kb.create_task(conn, title="ui blocked card", assignee="worker")
        kb.block_task(conn, tid, reason="blocked in ui", kind="transient")

    res = release_task_endpoint(tid, ReleaseTaskBody(reason="released from UI", force=True))
    assert res["ok"] is True
    assert res["task"]["status"] == "ready"
