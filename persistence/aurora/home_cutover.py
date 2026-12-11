"""Compatibility answers for the retired physical-cell reader selector."""
from __future__ import annotations


def physical_owner_override(scope) -> bool:
    return False


def physical_owner_enabled(transport, scope) -> bool:
    return False
