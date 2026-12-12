"""Real-home discovery for test isolation, independent of any storage backend."""

import os
import sys
from pathlib import Path


def real_platform_home() -> Path:
    """Resolve the unpatched account home even when a test replaces Path.home."""
    home = Path(os.path.expanduser("~"))
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(base) / "hermes" if base else home / "AppData" / "Local" / "hermes"
    else:
        root = home / ".hermes"
    return root.resolve()
