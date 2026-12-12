"""Aurora primary for shared metrics' consent, CAS latches and immutable outbox.

The existing scoped SQL transport supplies serialization and uncertain-commit safety.
A verified-import receipt activates this home; failures never reopen SQLite.
"""
from __future__ import annotations

from persistence.core.errors import StoreUnavailable, PersistenceError

import json
from dataclasses import replace
from pathlib import Path

from cron.storage.config import primary_config as _primary_config
from cron.storage.connection import Connection as ScopedConnection, Cursor
from hermes_constants import get_hermes_home


def primary_config(home: Path):
    """Metrics selection is independent of cron's explicit opt-out."""
    return _primary_config(home, store_flag="HERMES_AURORA_SHARED_METRICS")


def receipt_path(home: Path) -> Path:
    return home / "shared-metrics-aurora-primary.json"


def live_config(database_path: Path, *, home: Path | None = None):
    home = home or get_hermes_home().expanduser()
    if database_path.expanduser().resolve() != (home / "telemetry/shared_metrics/metrics.sqlite3").resolve():
        return None
    try:
        receipt = json.loads(receipt_path(home).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise StoreUnavailable("unreadable shared metrics activation receipt") from None
    config = primary_config(home)
    if config is None:
        raise StoreUnavailable("activated shared metrics requires Aurora primary configuration")
    config = replace(config, scope="metrics-" + config.scope)
    if (not isinstance(receipt, dict) or type(receipt.get("version")) is not int
            or receipt["version"] != 1 or receipt.get("scope") != config.scope):
        raise StoreUnavailable("invalid shared metrics activation receipt")
    return config


class Connection(ScopedConnection):
    """Same scoped transaction protocol as cron, a separate schema and lock identity."""

    _ROOT = "/v1/stores/pg-schema/shared_metrics"

    def read(self, sql, parameters=()):
        """Observe once without retaining a server transaction or acquiring a writer lock."""
        return self.exec_one(sql, parameters, read_only=True)

    def execute(self, sql, parameters=()):
        command = sql.strip().rstrip(";").upper()
        if command in {"COMMIT", "ROLLBACK"}:
            (self.commit if command == "COMMIT" else self.rollback)()
            return Cursor({"columns": [], "rows": [], "rowcount": -1})
        return super().execute(sql, parameters)