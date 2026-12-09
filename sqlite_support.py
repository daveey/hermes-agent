"""Retired engine helpers kept only for catalog import compatibility.

No engine is imported or opened. Plugins must use the profile persistence API;
raw local SQL connections are no longer a supported Hermes storage capability.
The original implementation exists only in explicit test fixtures.
"""
from persistence.core.errors import CapabilityUnsupported


def apply_wal_with_fallback(*args, **kwargs):
    """Refuse the retired local journal-mode capability."""
    raise CapabilityUnsupported("SQLite journal configuration is retired; use Aurora persistence")


def wal_mode(*args, **kwargs):
    """Refuse the retired local journal-mode capability."""
    raise CapabilityUnsupported("SQLite journal configuration is retired; use Aurora persistence")
