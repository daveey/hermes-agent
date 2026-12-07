"""Opt-in shell environment hygiene, not a security sandbox.

Existing credential/profile scrubbing runs first. Explicit policy overrides run last;
a shell can still load credentials from files, startup scripts or a token broker.
"""

from collections.abc import Mapping
from fnmatch import fnmatchcase
import json
from typing import Any


_CORE_KEYS = frozenset({
    "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "USER", "TZ",
})
_DEFAULT_EXCLUDES = ("*KEY*", "*SECRET*", "*TOKEN*")


def _matches(key: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(fnmatchcase(key.upper(), pattern.upper()) for pattern in patterns)


def filter_env(env: Mapping[str, str], policy: Mapping[str, Any] | None) -> dict[str, str]:
    """Copy *env*, select inheritance, exclude/include names, then apply explicit ``set``.

    ``None`` is unset and leaves existing behavior unchanged. An empty mapping opts
    into default secret-name exclusion. Patterns are case-insensitive shell globs.
    """
    if policy is None:
        return dict(env)
    inherit = policy.get("inherit", "all")
    if inherit not in {"all", "core", "none"}:
        raise ValueError("shell_environment_policy.inherit must be all, core or none")
    selected = {
        key: value for key, value in env.items()
        if inherit == "all" or (inherit == "core" and (key in _CORE_KEYS or key.startswith("HERMES_")))
    }
    excludes = list(policy.get("exclude", []))
    if not policy.get("ignore_default_excludes", False):
        excludes.extend(_DEFAULT_EXCLUDES)
    includes = policy.get("include_only", [])
    selected = {
        key: value for key, value in selected.items()
        if not _matches(key, excludes) and (not includes or _matches(key, includes))
    }
    selected.update(policy.get("set", {}))
    return selected


def configured_env(env: Mapping[str, str]) -> dict[str, str]:
    """Apply the owning profile's frozen terminal policy to a shell child only."""
    from terminal_backends.terminal_scope import terminal_env

    raw = terminal_env("TERMINAL_SHELL_ENVIRONMENT_POLICY")
    policy = json.loads(raw) if raw else None
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("terminal.shell_environment_policy must be a mapping")
    return filter_env(env, policy)
