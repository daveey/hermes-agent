"""Read-only, profile-scoped project change signals from the authoritative store."""
from __future__ import annotations

from pathlib import Path

from hermes_cli.control_plane import ControlPlaneClient, ControlPlaneError
from hermes_cli.project_store.aurora import open_primary


def project_revision(home: Path) -> tuple | None:
    """Aurora revision, or None for SQLite. Caller binds the home's profile scope.

    Use the writer's exact primary selection/credentials without opening projects_db
    (which initializes storage). The bridge enforces profile RLS; the scalar counts
    real row changes in their transaction, not attempted/rolled-back statements.
    Failures propagate so the watcher retains its last successful baseline.
    """
    connection = open_primary(home / "projects.db")
    if connection is None:
        return None
    client = ControlPlaneClient(connection.url, token=connection.token, timeout=0.5)
    try:
        # The CP coalesces this fixed observation for <=2s across idle callers.
        # It is never used by project writers or their read-modify-write paths.
        result = client.request("POST", "/v1/stores/pg-schema/projects/observe",
                                body={"profile": connection.profile})
    except ControlPlaneError as exc:
        if exc.status != 404:
            raise
        # Rolling rollout: only an absent new route selects the old fresh read.
        result = client.request("POST", "/v1/stores/pg-schema/projects/exec", body={
            "profile": connection.profile,
            "read_only": True,
            "statements": [{"sql": "SELECT COALESCE(MAX(revision),0) FROM change_revisions",
                            "params": []}],
        })
    revision = result["results"][0]["rows"][0][0]
    if type(revision) is not int or revision < 0:
        raise ValueError("Invalid Aurora projects revision")
    return ("aurora", connection.url, connection.profile, revision)
