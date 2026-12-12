"""Online activation for an opted-out home with no metric or send history.

Run as a module in the target profile. Nonempty history deliberately requires a
separate full importer; it must never be discarded by this empty-store path.
"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from cron.storage.config import primary_config
from hermes_cli.config import read_raw_config_readonly
from hermes_constants import get_hermes_home
from utils import atomic_json_write

from .aurora import Connection, receipt_path
from .handoff import admission


def data_fence(path: Path) -> list[list[int | str] | None]:
    result = []
    for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            stat = item.stat()
            result.append([item.name, stat.st_mtime_ns, stat.st_size])
        except FileNotFoundError:
            result.append(None)
    return result


def empty_snapshot(path: Path) -> dict[str, list]:
    """Read-only, all-table validation before copying the small consent-clock state."""
    if not path.exists():
        return {"telemetry_state": [], "consent_marks": []}
    raise ValueError("Local metrics files are retired; an offline full-history migration is required")


def copy_empty_state(path: Path, config) -> None:
    rows = empty_snapshot(path)
    statements = [
        ("INSERT INTO telemetry_state VALUES (?,?) ON CONFLICT DO NOTHING", row)
        for row in rows["telemetry_state"]
    ]
    statements.extend(
        ("INSERT INTO consent_marks(name,stamp) VALUES (?,?) ON CONFLICT(name)"
         " DO UPDATE SET stamp = MAX(consent_marks.stamp, excluded.stamp)", row)
        for row in rows["consent_marks"]
    )
    statements.append(("SELECT name,stamp FROM consent_marks", ()))
    # One stateless request: the CP commits the whole batch or none of it.
    connection = Connection(config)
    try:
        marks = dict(connection.exec_batch(statements)[-1].fetchall())
    finally:
        connection.close()
    if any(marks.get(name, "") < stamp for name, stamp in rows["consent_marks"]):
        raise RuntimeError("consent clock catch-up parity failed")


def activate(*, quiet_seconds: float = 5.0) -> dict:
    if quiet_seconds < 1:
        raise ValueError("quiet window must be at least one second")
    home = get_hermes_home().expanduser().resolve()
    policy = ((read_raw_config_readonly() or {}).get("telemetry") or {}).get("shared_metrics") or {}
    if policy.get("enabled") is not False or policy.get("send") is not False:
        raise ValueError("empty-store activation requires explicit collection/send opt-out")
    config = primary_config(home)
    if config is None:
        raise ValueError("Aurora primary configuration required")
    config = replace(config, scope="metrics-" + config.scope)
    path = home / "telemetry/shared_metrics/metrics.sqlite3"
    with admission(home):
        before = data_fence(path)
        copy_empty_state(path, config)
        time.sleep(quiet_seconds)
        if data_fence(path) != before:
            raise RuntimeError("source changed during quiet window; retry without activation")
        receipt = {"version": 1, "scope": config.scope, "source_fence": before,
                   "activated_at": time.time(), "history": "verified-empty-opted-out"}
        atomic_json_write(receipt_path(home), receipt, mode=0o600, fsync_dir=True)
        # Admission remains fenced through catch-up. A failure keeps primary sticky.
        copy_empty_state(path, config)
        receipt["post_activation_fence"] = data_fence(path)
        atomic_json_write(receipt_path(home), receipt, mode=0o600, fsync_dir=True)
    return receipt


if __name__ == "__main__":
    print(json.dumps(activate(), sort_keys=True))