"""Aurora control-plane connection (``methods_aurora.py``).

The Desktop drawer talks to Aurora over its own HTTP/SSE client; this is how it learns where and
with which bearer token, resolved for the focused profile (``control_plane.url`` / ``token_env`` or
the ``HERMES_CONTROL_PLANE_*`` / ``HERMES_AURORA_CP_*`` aliases). The token is a credential: it
travels only in this authenticated reply, never in a status payload, event or log.
"""

from __future__ import annotations

from .base import Result
from .common import ProfileParams
from .registry import method


class AuroraConnection(Result):
    """``base_url`` has no trailing slash. ``token`` is null when the control plane takes no bearer."""

    base_url: str
    token: str | None = None


class AuroraConnectionResult(Result):
    """``connection`` is null when no Aurora control plane is configured for the profile."""

    connection: AuroraConnection | None = None


method("aurora.connection", params=ProfileParams, result=AuroraConnectionResult,
       doc="Resolved Aurora control-plane base URL and bearer token for the focused profile, or null when unconfigured.")
