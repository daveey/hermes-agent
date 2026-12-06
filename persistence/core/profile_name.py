"""Derive the original history profile stamp from a physical store home.

The scope's display label cannot grant a legacy history claim. A moved or
non-profile directory has no stamp, preserving the original default comparison.
"""
from __future__ import annotations

import logging
from pathlib import Path

# Retain the original store-owner diagnostic channel for callers of the shared rule.
logger = logging.getLogger('hermes_state')


def profile_name_at_home(home: Path) -> str | None:
    try:
        from hermes_constants import PROFILE_ID_RE, get_default_hermes_root

        root = get_default_hermes_root().resolve()
        parent = home.resolve()
        if parent == root:
            return 'default'
        if parent.parent == root / 'profiles' and PROFILE_ID_RE.fullmatch(parent.name):
            return parent.name
    except Exception:  # health: allow BLE001 -- an underivable profile is None, never a fabricated owner
        logger.debug('own-profile derivation failed', exc_info=True)
    return None
