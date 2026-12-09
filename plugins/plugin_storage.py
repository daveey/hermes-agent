"""Per-plugin persistent storage: ``<hermes home>/plugin-data/<name>/``.

Plugins must NOT park state in ``<hermes home>/plugins/<name>/`` (the install dir, deleted by
``remove`` and git-pulled by ``update``). Secrets are deliberately NOT part of this convention —
credential reads go through ``agent.secret_scope`` / ``.env``.
Usage: ``plugin_data_dir("my-plugin") / "state.json"``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NoReturn

from persistence import CapabilityUnsupported

__all__ = ["plugin_data_dir", "plugin_db"]

# Mirrors the plugin-name shape `hermes plugins install` accepts (no separators/traversal).
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def _validate_name(name: str) -> str:
    if not _NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid plugin name for storage: {name!r}")
    return name


def plugin_data_dir(name: str) -> Path:
    """Return (and create) ``<hermes home>/plugin-data/<name>/``; resolves ``get_hermes_home()`` on
    every call so it follows the active profile — don't cache across profile switches.

    Raises ``FileNotFoundError`` when the active named profile was deleted or renamed (a session
    still bound to it) instead of recreating that profile's home."""
    from hermes_constants import get_hermes_home, mkdir_under_hermes_home
    return mkdir_under_hermes_home(get_hermes_home() / "plugin-data" / _validate_name(name))


def plugin_db(name: str, filename: str = "data.db") -> NoReturn:
    """Refuse the legacy SQL extension API before creating or opening any plugin data."""
    _validate_name(name)
    if Path(filename).name != filename or filename in {"", ".", ".."} or "\\" in filename:
        raise ValueError(f"invalid plugin db filename: {filename!r}")
    raise CapabilityUnsupported("plugin_db (legacy SQLite extension)")
