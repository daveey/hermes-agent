"""Supported, narrow runtime helpers for interactive-launch plugins.

These helpers neither authorize commands nor execute them. Launchers must retain
normal approval, placement, spend and hosted-scope checks before using the result.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal

from tools.control import poll_tool_control as _poll_tool_control

__all__ = ["interactive_launch_argv", "interactive_launch_env", "poll_tool_control"]

# Remove capabilities, not just keys present on the sending process. The same
# policy is embedded in argv and evaluated in the destination server's environment.
_PRIVATE_PREFIXES = (
    "HERMES_KANBAN_", "HERMES_CONTROL_PLANE_", "HERMES_CP_", "HERMES_AURORA_CP_",
    "HERMES_WORKER_", "HERMES_CHILD_SETTLEMENT_", "HERMES_OBSERVER_", "HERMES_WATCHDOG_",
)
_PRIVATE_KEYS = (
    "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_RPC_TOKEN", "HERMES_RPC_URL",
    "HERMES_CRON_SESSION", "HERMES_RUN_RESULT_FILE", "HERMES_UI_SESSION_ID",
    "HERMES_SESSION_ID", "HERMES_SESSION_KEY", "HERMES_SESSION_SCOPE_ID",
)


def interactive_launch_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Copy an explicit environment without worker/control/observer capabilities.

    Keep profile, toolchain and safety policy settings. Only the reserved kanban
    session source is removed; other sources survive. Unlike delegated-child
    scrubbing this does not mint a board write fence: this is an explicit human
    interactive launch, not a worker descendant or an authorization primitive.
    """
    cleaned = {key: value for key, value in environ.items()
               if key not in _PRIVATE_KEYS and not key.startswith(_PRIVATE_PREFIXES)}
    if cleaned.get("HERMES_SESSION_SOURCE") == "kanban":
        del cleaned["HERMES_SESSION_SOURCE"]
        cleaned.pop("HERMES_SESSION_SOURCE_EXPLICIT", None)
    return cleaned


def interactive_launch_argv(argv: Sequence[str]) -> list[str]:
    """Wrap argv for destination-side cleanup, without running or shell-parsing it.

    Requires ``env`` and ``python3`` on the destination PATH (POSIX launchers).
    Pass the returned list as argv, never interpolate it into shell source. The
    destination Python uses only stdlib, needs no Hermes installation, and execs
    the original argv unchanged after scrubbing the actual inherited environment.
    """
    if isinstance(argv, (str, bytes)) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        raise ValueError("interactive launch requires a nonempty string argv without NULs")
    if not argv[0]:
        raise ValueError("interactive launch executable must not be empty")
    policy = repr((_PRIVATE_PREFIXES, _PRIVATE_KEYS))
    script = (
        "import os,sys; prefixes,keys=" + policy + "; "
        "e={k:v for k,v in os.environ.items() if k not in keys and not k.startswith(prefixes)}; "
        "reserved=e.get('HERMES_SESSION_SOURCE')=='kanban'; "
        "[e.pop(k,None) for k in ('HERMES_SESSION_SOURCE','HERMES_SESSION_SOURCE_EXPLICIT') if reserved]; "
        "os.execvpe(sys.argv[1],sys.argv[1:],e)"
    )
    return ["env", "python3", "-I", "-c", script, *argv]


def poll_tool_control() -> Literal["continue", "yield", "stop"]:
    """Observe only the current bound synchronous invocation's stop/yield.

    Stop persists and wins; yield is atomically consumed once across current and
    acting-for aliases. Unbound, ended and asyncio-task calls raise RuntimeError,
    never report a healthy false or consume another task's thread-addressed bit.
    Context-copied synchronous deadline work borrows the dispatch lifetime, not
    the recycled deadline thread's identity. No foreign tid/session is accepted.
    """
    return _poll_tool_control()
