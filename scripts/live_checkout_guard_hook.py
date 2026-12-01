#!/usr/bin/env python3
"""Pre-commit hook refusing direct commits in the live Hermes main checkout.

Commits in linked/detached worktrees and non-live clones (e.g. CI checkouts or
throwaway clones) are always allowed. Human break-glass via
``HERMES_LIVE_COMMIT_OK=1`` is honoured only when no agent environment variable
is set.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from typing import TextIO

AGENT_ENV_VARS: tuple[str, ...] = (
    "HERMES_AGENT",
    "HERMES_SESSION_ID",
    "CLAUDECODE",
    "ANTIGRAVITY_AGENT",
    "CODEX_THREAD_ID",
)
BREAK_GLASS_ENV = "HERMES_LIVE_COMMIT_OK"


def _expand_path(raw: str, env: Mapping[str, str]) -> str:
    if raw == "~" or raw.startswith(("~/", "~\\")):
        home = env.get("HOME") or os.path.expanduser("~")
        return home + raw[1:]
    return raw


def _resolve(raw: str, base: str) -> str:
    path = raw if os.path.isabs(raw) else os.path.join(base, raw)
    return os.path.realpath(path)


def live_checkout_targets(env: Mapping[str, str]) -> set[str]:
    """Return resolved realpaths considered live main checkouts."""
    targets: set[str] = set()
    live_override = (env.get("LIVE_CORE_CHECKOUT") or "").strip()
    if live_override:
        targets.add(os.path.realpath(_expand_path(live_override, env)))
    hermes_home_raw = (env.get("HERMES_HOME") or "").strip()
    if hermes_home_raw:
        hermes_home = _expand_path(hermes_home_raw, env)
    else:
        home = env.get("HOME") or os.path.expanduser("~")
        hermes_home = os.path.join(home, ".hermes")
    targets.add(os.path.realpath(os.path.join(hermes_home, "hermes-agent")))
    return targets


def _git_checkout_paths(cwd: str, env: Mapping[str, str]) -> tuple[str, str, str] | None:
    proc = subprocess.run(
        ["git", "rev-parse", "--git-dir", "--git-common-dir", "--show-toplevel"],
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 3:
        return None
    base = os.path.realpath(cwd)
    return (
        _resolve(lines[0], base),
        _resolve(lines[1], base),
        _resolve(lines[2], base),
    )


def check_live_checkout(
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Return 0 when committing is allowed, 1 when refused."""
    active_env = os.environ if env is None else env
    err = sys.stderr if stderr is None else stderr
    workdir = os.getcwd() if cwd is None else cwd

    git_paths = _git_checkout_paths(workdir, active_env)
    if git_paths is None:
        print(
            "live-checkout-guard: unable to inspect git checkout via `git rev-parse`; "
            "refusing commit fail-closed.",
            file=err,
        )
        return 1

    git_dir, git_common_dir, toplevel = git_paths
    if git_dir != git_common_dir:
        return 0

    if toplevel not in live_checkout_targets(active_env):
        return 0

    active_agents = [var for var in AGENT_ENV_VARS if active_env.get(var)]
    break_glass = active_env.get(BREAK_GLASS_ENV) == "1"
    if break_glass and not active_agents:
        print(
            f"live-checkout-guard: allowing live-checkout commit via {BREAK_GLASS_ENV}=1.",
            file=err,
        )
        return 0

    if break_glass and active_agents:
        joined = ", ".join(active_agents)
        print(
            f"live-checkout-guard: refusing commit in live checkout ({toplevel}).\n"
            f"{BREAK_GLASS_ENV}=1 break-glass is disabled in agent sessions "
            f"(detected: {joined}).\n"
            "Use a detached worktree instead:\n"
            "  hermes-core-wt new <slug>\n"
            "  # or: git worktree add --detach <path> origin/main",
            file=err,
        )
        return 1

    print(
        f"live-checkout-guard: refusing direct commit in live checkout ({toplevel}).\n"
        "Never commit directly in the live main checkout. Use a detached worktree instead:\n"
        "  hermes-core-wt new <slug>\n"
        "  # or: git worktree add --detach <path> origin/main\n"
        f"(Human-only emergency break-glass outside agent sessions: {BREAK_GLASS_ENV}=1)",
        file=err,
    )
    return 1


def main() -> int:
    return check_live_checkout()


if __name__ == "__main__":
    raise SystemExit(main())
