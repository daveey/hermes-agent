"""Validate exact tested source targets without widening their authority to arbitrary commits."""
from __future__ import annotations

import re
from pathlib import Path


def full_sha(value: str) -> str:
    """Only a complete canonical object id, never a ref, revision expression or abbreviated id."""
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("--up-to requires a full 40-character lowercase commit SHA")
    return value


def select_pin(pin: str, git_cmd: list[str] | None, root: Path, channel_ref: str) -> str:
    """Fetch only the tracked channel and prove HEAD <= pin <= channel before any tree write.

    An unknown relation (including an unavailable channel or incomplete shallow history) refuses.
    Git-less archive fallbacks cannot prove ancestry and must not guess from a successful download.
    """
    from hermes_cli.update_cmd import _git_run

    full_sha(pin)
    if git_cmd is None:
        raise ValueError("--up-to requires a Git checkout to verify tracked-channel ancestry")
    shallow = _git_run(git_cmd, ["rev-parse", "--is-shallow-repository"], cwd=root, check=True)
    fetch = ["fetch", "--no-tags"]
    if shallow.stdout.strip() == "true":
        fetch.append("--unshallow")
    # A branch is fetched into its explicit remote-tracking ref; a published release is a SHA.
    remote_ref = (f"+refs/heads/{channel_ref[7:]}:refs/remotes/{channel_ref}"
                  if channel_ref.startswith("origin/") else channel_ref)
    _git_run(git_cmd, [*fetch, "origin", remote_ref], cwd=root, check=True, network=True)
    resolved = _git_run(git_cmd, ["rev-parse", "--verify", f"{pin}^{{commit}}"], cwd=root)
    if resolved.returncode != 0 or resolved.stdout.strip() != pin:
        raise ValueError("--up-to target is not an available commit in the tracked channel")
    for ancestor, descendant in ((pin, channel_ref), ("HEAD", pin)):
        if _git_run(git_cmd, ["merge-base", "--is-ancestor", ancestor, descendant], cwd=root).returncode != 0:
            raise ValueError("--up-to requires HEAD to fast-forward to a commit reachable from the tracked channel")
    return pin


def pin_apply_target(args, git_cmd, root: Path, selected: tuple, request: dict, stop) -> tuple:
    """Constrain the existing channel selection; retain its completion, pause and rollback machinery."""
    import subprocess

    from hermes_cli.update_cmd_common import _record_stop

    pin = getattr(args, "up_to", None)
    if pin is None:
        return selected
    try:
        pin = select_pin(pin, git_cmd, root, selected[0])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"✗ Cannot apply --up-to: {exc}. No update was applied.")
        _record_stop("target_unresolved")
        stop()
        raise SystemExit(1) from exc
    request["expected_sha"] = pin
    # An earlier published ancestor must not label the pin with the channel tip's release tag.
    if pin != selected[1]:
        request.pop("release_tag", None)
    return pin, pin, False, selected[3]
