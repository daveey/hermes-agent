"""Exact tested targets must neither widen to the channel tip nor escape its history."""
import argparse

import pytest

from hermes_cli import main, source_releases, update_cmd
from hermes_cli.subcommands.update import build_update_parser
from tests.hermes_cli import test_update_target_identity as helpers

update_tree = helpers.update_tree
git = helpers.git


def arguments(t, *extra):
    parser = argparse.ArgumentParser()
    build_update_parser(parser.add_subparsers(), cmd_update=main.cmd_update)
    return parser.parse_args(["update", "--yes", "--channel", "main", "--up-to", t.wanted, *extra])


@pytest.mark.parametrize("value", ["main", "a" * 39, "g" * 40, "a" * 41, "--all"])
def test_pin_requires_a_full_commit_id(value):
    parser = argparse.ArgumentParser()
    build_update_parser(parser.add_subparsers(), cmd_update=main.cmd_update)
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["update", f"--up-to={value}"])
    assert stopped.value.code == 2


@pytest.mark.parametrize("branch", [None, "chosen"])
def test_update_stops_at_tested_ancestor_not_newer_channel_tip(update_tree, monkeypatch, branch):
    t = update_tree
    if branch:
        git(t.origin, "branch", branch, t.newer)
    args = arguments(t, *(["--branch", branch] if branch else []))
    monkeypatch.setattr(main, "_sync_with_upstream_if_needed",
                        lambda *a, **k: pytest.fail("pin must not merge upstream"))
    main.cmd_update(args)
    assert git(t.clone, "rev-parse", "HEAD") == t.wanted
    assert (t.clone / "content.txt").read_text() == "release\n"
    assert len(t.requests) == 1 and t.requests[0]["expected_sha"] == t.wanted
    assert git(t.clone, "rev-parse", "retained-branch") == t.base


def _foreign(t, args):
    git(t.clone, "checkout", "-qb", "foreign")
    (t.clone / "foreign.txt").write_text("not published\n")
    git(t.clone, "add", ".")
    git(t.clone, "-c", "commit.gpgsign=false", "commit", "-qm", "private")
    args.up_to = git(t.clone, "rev-parse", "HEAD")
    git(t.clone, "checkout", "-q", "retained-branch")


def _missing(t, args):
    args.up_to = "f" * 40


def _behind(t, args):
    git(t.clone, "fetch", "-q", "origin")
    git(t.clone, "checkout", "-q", "--detach", t.newer)


def _diverged(t, args):
    (t.clone / "local.txt").write_text("local\n")
    git(t.clone, "add", ".")
    git(t.clone, "-c", "commit.gpgsign=false", "commit", "-qm", "local")


def _fetch_failed(t, args):
    git(t.clone, "remote", "set-url", "origin", str(t.origin / "absent"))


@pytest.mark.parametrize("setup", [_foreign, _missing, _behind, _diverged, _fetch_failed])
def test_invalid_pin_refuses_before_checkout_or_completion(update_tree, setup):
    t = update_tree
    args = arguments(t)
    setup(t, args)
    before = git(t.clone, "rev-parse", "HEAD")
    (t.clone / "dirty.txt").write_text("keep me\n")
    status = git(t.clone, "status", "--porcelain")
    with pytest.raises(SystemExit) as stopped:
        main.cmd_update(args)
    assert stopped.value.code != 0
    assert git(t.clone, "rev-parse", "HEAD") == before
    assert git(t.clone, "status", "--porcelain") == status
    assert t.requests == []


def test_pin_at_head_is_exact_noop(update_tree):
    t = update_tree
    args = arguments(t)
    args.up_to = t.base
    main.cmd_update(args)
    assert git(t.clone, "rev-parse", "HEAD") == t.base
    assert len(t.requests) == 1 and t.requests[0]["expected_sha"] == t.base


def test_published_release_bounds_the_pin_not_main(update_tree, monkeypatch):
    t = update_tree
    helpers._publish_stable(monkeypatch, t)
    args = arguments(t, "--channel", "stable")
    args.up_to = t.newer
    with pytest.raises(SystemExit):
        main.cmd_update(args)
    assert git(t.clone, "rev-parse", "HEAD") == t.base
    assert not t.requests


def test_shallow_install_proves_ancestry_before_applying(update_tree):
    t = update_tree
    # Recreate only the fixture checkout, retaining the old install commit as a shallow tip.
    shallow = t.clone.parent / "shallow"
    git(t.clone.parent, "clone", "-q", "--depth=1", t.origin.as_uri(), str(shallow))
    git(shallow, "fetch", "-q", "--depth=1", "origin", t.base)
    git(shallow, "checkout", "-q", "--detach", t.base)
    # The command must deepen the channel, not assume a missing ancestry edge means consent.
    from hermes_cli.update_targets.pin import select_pin
    selected = select_pin(t.wanted, ["git"], shallow, "origin/main")
    assert selected == t.wanted
    assert git(shallow, "rev-parse", "HEAD") == t.base


def test_zip_cannot_claim_channel_ancestry(update_tree):
    from hermes_cli.update_targets.pin import select_pin
    with pytest.raises(ValueError, match="Git"):
        select_pin(update_tree.wanted, None, update_tree.clone, "origin/main")

@pytest.mark.parametrize("managed", ["npm", "eol"])
def test_rejected_pin_preserves_managed_dirt_before_git_preparation(update_tree, managed):
    t = update_tree
    path = t.clone / ("package-lock.json" if managed == "npm" else "content.txt")
    path.write_bytes(b"baseline\n")
    git(t.clone, "add", ".")
    git(t.clone, "-c", "commit.gpgsign=false", "commit", "-qm", "managed baseline")
    path.write_bytes(b"local lockfile change\n" if managed == "npm" else b"baseline\r\n")
    git(t.clone, "config", "core.autocrlf", "true")
    before = (git(t.clone, "rev-parse", "HEAD"), git(t.clone, "status", "--porcelain"), path.read_bytes())
    args = arguments(t)
    args.up_to = "f" * 40
    with pytest.raises(SystemExit):
        main.cmd_update(args)
    assert (git(t.clone, "rev-parse", "HEAD"), git(t.clone, "status", "--porcelain"), path.read_bytes()) == before
    assert git(t.clone, "config", "--get", "core.autocrlf") == "true"
    assert not t.requests
