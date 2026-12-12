"""Durable aggregation and local export for Hermes shared metrics."""

from __future__ import annotations

import atexit
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Any

from hermes_cli.project_store.transactions import write_txn
from cron.storage.connection import Row
from persistence.core.errors import StoreUnavailable, PersistenceError
from hermes_constants import get_hermes_home
from utils import atomic_json_write

from .shared_metrics_contract import (
    CLIENT_ACTIVE_METRIC,
    COUNTER_METRICS,
    FEATURE_ADOPTION_METRIC,
    INSTALL_SNAPSHOT_METRIC,
    MILESTONE_METRIC,
    MODEL_ROUTE_METRIC,
    SUM_METRICS,
    client_resource_is_valid,
    counter_dimensions_are_valid,
)
from .shared_metrics_drift import conform_counter_dimensions, counter_dimensions_shape_is_known
from .metrics_store.aurora import Connection as AuroraConnection, live_config
from .metrics_store.handoff import admission


_PACKAGE_SCHEMA_VERSION = "hermes.shared_metrics.v4"
_STORE_SCHEMA_VERSION = "2"
_BUSY_TIMEOUT_MS = 250
_SCHEMA_BUSY_TIMEOUT_MS = 5_000
# Writes a busy store could not take within _BUSY_TIMEOUT_MS, kept in memory for the next write.
_DEFERRED_WRITES_MAX = 1_024
_LOCAL_HISTORY_RETENTION_DAYS = 30
_ACTIVE_INSTALL_STATE_KEY = "client_active_recorded_at"
_INSTALL_SNAPSHOT_STATE_KEY = "install_snapshot_recorded_at"
_MILESTONE_STATE_PREFIX = "milestone:"
_FEATURE_STATE_PREFIX = "feature:"
_DAILY_ONCE_STATE_PREFIX = "daily_once:"
_ACTIVE_INSTALL_INTERVAL = timedelta(hours=24)
# Column order of the client resource in every counter_aggregates statement.
_RESOURCE_COLUMNS = ("hermes_version", "os_family", "architecture", "install_method")

_CREATE_TELEMETRY_STATE_SQL = """
            CREATE TABLE IF NOT EXISTS telemetry_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
_CREATE_COUNTER_AGGREGATES_SQL = """
            CREATE TABLE IF NOT EXISTS counter_aggregates (
                period_start TEXT NOT NULL,
                metric_name TEXT NOT NULL,
                hermes_version TEXT NOT NULL,
                os_family TEXT NOT NULL,
                architecture TEXT NOT NULL,
                install_method TEXT NOT NULL,
                dimensions_json TEXT NOT NULL,
                value INTEGER NOT NULL,
                packaged_value INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (
                    period_start, metric_name, hermes_version, os_family, architecture,
                    install_method, dimensions_json
                )
            )
            """
_CREATE_PACKAGE_OUTBOX_SQL = """
            CREATE TABLE IF NOT EXISTS package_outbox (
                package_id TEXT PRIMARY KEY,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                exported_at TEXT
            )
            """
# ``send_consent_windows`` records consent as explicit intervals rather than a moving
# day-stamp: opened when send consent is observed, heartbeat-confirmed on every later
# observation, closed at the LAST CONFIRMED moment (never "now") on withdrawal. Additive
# like the send columns; old readers never touch these tables.
_CREATE_CONSENT_TABLES_SQL = (
    """
            CREATE TABLE IF NOT EXISTS send_consent_windows (
                opened_at TEXT NOT NULL,
                last_confirmed_at TEXT NOT NULL,
                closed_at TEXT
            )
            """,
    """
            CREATE TABLE IF NOT EXISTS consent_marks (
                name TEXT PRIMARY KEY CHECK (name IN ('obs', 'data')),
                stamp TEXT NOT NULL
            )
            """,
)
# v1 -> v2: the resource columns were added to the counter primary key.
_MIGRATE_V1_SQL = (
    "ALTER TABLE counter_aggregates RENAME TO counter_aggregates_v1",
    _CREATE_COUNTER_AGGREGATES_SQL,
    """
            INSERT INTO counter_aggregates(
                period_start, metric_name, hermes_version, os_family, architecture,
                install_method, dimensions_json, value, packaged_value
            )
            SELECT
                period_start, metric_name, hermes_version, 'unknown', 'unknown', 'unknown',
                dimensions_json, value, packaged_value
            FROM counter_aggregates_v1
            """,
    "DROP TABLE counter_aggregates_v1",
)
_PENDING_PERIOD_COUNT_SQL = """
                SELECT COUNT(*) AS period_count FROM (
                    SELECT period_start, hermes_version, os_family, architecture, install_method
                    FROM counter_aggregates WHERE value > packaged_value
                    GROUP BY period_start, hermes_version, os_family, architecture, install_method
                )
                """
_INCREMENT_COUNTER_SQL = """
            INSERT INTO counter_aggregates(
                period_start, metric_name, hermes_version, os_family, architecture,
                install_method, dimensions_json, value, packaged_value
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(
                period_start, metric_name, hermes_version, os_family, architecture,
                install_method, dimensions_json
            )
            DO UPDATE SET value = counter_aggregates.value + excluded.value
            """
# (column, declaration) added to package_outbox for transmission bookkeeping.
_SEND_COLUMNS = (
    # When the 202 was received. NULL = never acknowledged.
    ("sent_at", "TEXT"),
    # NULL/'pending' = eligible, 'sent' = done, 'rejected' = permanent 400.
    ("send_state", "TEXT"),
    ("send_attempts", "INTEGER NOT NULL DEFAULT 0"),
    # Earliest next attempt; enforces backoff across process restarts.
    ("next_attempt_at", "TEXT"),
    ("last_error", "TEXT"),
    # The install_id actually transmitted, frozen on the first attempt so retries stay
    # byte-identical; the body is recomputed from payload_json.
    ("sent_install_id", "TEXT"),
    # Rewritten on every claim. Settlement and the pre-POST revalidation are compare-and-set
    # on it, so a claimant whose lease lapsed loses authority the moment another process
    # reclaims (else a suspended sender double-POSTs).
    ("claim_token", "TEXT"),
)

logger = logging.getLogger(__name__)

# Every store in this process that ever deferred a write, the per-profile runtimes' stores and the
# ones no runtime owns alike (the root profile's host-level active-profiles accumulator, the Desktop
# store). ``os._exit`` skips each store's atexit drain, so a hard exit drains this set instead.
_DEFERRING_STORES: list[SharedMetricsStore] = []
_DEFERRING_STORES_LOCK = threading.Lock()


def drain_deferring_stores(deadline: float) -> None:
    """Write every store's deferred rows before an ``os._exit``, waiting on a busy store no later
    than ``deadline`` (``time.monotonic``). Each deferred write runs against the store that deferred
    it, so one profile's rows never land in another's database."""
    with _DEFERRING_STORES_LOCK:
        stores = list(_DEFERRING_STORES)
    for store in stores:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return
        store.drain_deferred(busy_timeout_ms=remaining_ms)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _isoformat(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _compact_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _row_resource(row: Row) -> dict[str, str]:
    return {column: row[column] for column in _RESOURCE_COLUMNS}


def _ensure_private(path: Path, mode: int) -> None:
    if mode == 0o700:
        path.mkdir(parents=True, exist_ok=True, mode=mode)
    else:
        path.touch(mode=mode, exist_ok=True)
    try:
        path.chmod(mode)
    except OSError:
        pass


class SharedMetricsStore:
    """Persist allowlisted counters and export immutable delta packages."""

    def __init__(
        self, database_path: Path | None = None, outbox_directory: Path | None = None
    ) -> None:
        self._home = get_hermes_home().expanduser().resolve()
        root = self._home / "telemetry" / "shared_metrics"
        self.database_path = database_path or root / "metrics.sqlite3"
        self.outbox_directory = outbox_directory or root / "outbox"
        _ensure_private(self.database_path.parent, 0o700)
        _ensure_private(self.outbox_directory, 0o700)
        self._live = self.database_path.expanduser().resolve() == root / "metrics.sqlite3"
        self._primary = None
        self._ensure_schema()
        self._deferred: list[Callable[[AuroraConnection], None] | tuple[str, tuple]] = []
        self._deferred_lock = threading.Lock()
        self._drain_at_exit = False

    def record_model_call(self, dimensions: dict[str, str], resource: dict[str, str]) -> None:
        """Increment the terminal model-call counter for the current UTC day."""
        self.record_counter(MODEL_ROUTE_METRIC, dimensions, resource)

    def record_client_active(self, resource: dict[str, str]) -> bool:
        """Record this install at most once in any rolling 24-hour window."""
        return self._record_once_per_interval(
            _ACTIVE_INSTALL_STATE_KEY, CLIENT_ACTIVE_METRIC, {}, resource
        )

    def record_install_snapshot(self, dimensions: dict[str, str], resource: dict[str, str]) -> bool:
        """Record the configuration snapshot at most once in any rolling 24-hour window."""
        return self._record_once_per_interval(
            _INSTALL_SNAPSHOT_STATE_KEY, INSTALL_SNAPSHOT_METRIC, dimensions, resource
        )

    def install_snapshot_due(self) -> bool:
        """Cheap read so the producer skips collecting a snapshot the latch would drop."""
        with self._connection() as connection:
            row = connection.read(
                "SELECT value FROM telemetry_state WHERE key = ?", (_INSTALL_SNAPSHOT_STATE_KEY,)
            ).fetchone()
        last = self._parse_state_timestamp(row["value"]) if row is not None else None
        now = _utc_now()
        return last is None or last > now or now >= last + _ACTIVE_INSTALL_INTERVAL

    def _record_once_per_interval(
        self, state_key: str, metric_name: str, dimensions: dict[str, str],
        resource: dict[str, str],
    ) -> bool:
        """Transactional compare-and-set latch shared by concurrent Hermes processes."""
        self._validate_counter(metric_name, dimensions, resource)
        now = _utc_now()
        # Parse timestamps in Python exactly as before, then compare the raw observed
        # value inside one atomic batch. A concurrent winner invalidates the whole plan;
        # reread only after an acknowledged no-op, never after an uncertain commit.
        for _ in range(8):
            with self._connection() as connection:
                row = connection.read(
                    "SELECT value FROM telemetry_state WHERE key = ?", (state_key,)
                ).fetchone()
                last_recorded = self._parse_state_timestamp(row["value"]) if row is not None else None
                correction = last_recorded is not None and last_recorded > now
                if last_recorded is not None and not correction and now < last_recorded + _ACTIVE_INSTALL_INTERVAL:
                    return False
                if row is None:
                    predicate = "NOT EXISTS (SELECT 1 FROM telemetry_state WHERE key = ?)"
                    guard = (state_key,)
                else:
                    predicate = "EXISTS (SELECT 1 FROM telemetry_state WHERE key = ? AND value = ?)"
                    guard = (state_key, row["value"])
                statements = []
                if not correction:
                    counter_sql, counter_params = self._counter_statement(
                        metric_name, dimensions, resource, now.date().isoformat()
                    )
                    counter_sql = counter_sql.replace(
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                        f"SELECT ?, ?, ?, ?, ?, ?, ?, ?, 0 WHERE {predicate}",
                    )
                    statements.extend([
                        ("INSERT INTO telemetry_state(key, value) SELECT 'install_id', ? WHERE " + predicate
                         + " ON CONFLICT(key) DO NOTHING", (str(uuid.uuid4()), *guard)),
                        (counter_sql, (*counter_params, *guard)),
                    ])
                statements.append((
                    "INSERT INTO telemetry_state(key, value) SELECT ?, ? WHERE " + predicate
                    + " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (state_key, _isoformat(now), *guard),
                ))
                results = connection.exec_batch(statements)
            if results[-1].rowcount:
                return not correction
        raise StoreUnavailable("shared metrics interval latch contention")

    def record_counter(
        self, metric_name: str, dimensions: dict[str, str], resource: dict[str, str],
        amount: int = 1,
    ) -> None:
        """Add ``amount`` (1 for event counters, a token count for sums) for the current UTC day."""
        self._validate_counter(metric_name, dimensions, resource)
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 1 or (
            amount != 1 and metric_name not in SUM_METRICS
        ):
            raise ValueError(f"Unsupported amount for shared metric: {metric_name}")
        period_start = _utc_now().date().isoformat()
        self._write_or_defer(self._counter_statement(
            metric_name, dimensions, resource, period_start, amount
        ))

    def update_rollup_state(
        self, state_key: str,
        update: Callable[[dict[str, Any] | None], tuple[dict[str, Any], list[tuple[str, dict, dict, str] | tuple[str, dict, dict, str, int]]]],
    ) -> None:
        """Reduce JSON state and record its closed counters in one guarded atomic batch.

        ``update`` must be a pure state reducer: acknowledged CAS misses may invoke it
        again with the winning state. Invalid counters are dropped. A busy store defers
        the update; an uncertain write is never replayed.
        """
        self._write_or_defer(lambda connection: self._update_rollup_state(connection, state_key, update))

    def _update_rollup_state(
        self, connection: AuroraConnection, state_key: str,
        update: Callable[[dict[str, Any] | None], tuple[dict[str, Any], list[tuple[str, dict, dict, str] | tuple[str, dict, dict, str, int]]]],
    ) -> None:
        from .metrics_store.rollup import update_rollup

        update_rollup(self, connection, state_key, update)

    def recorded_milestones(self) -> frozenset[str]:
        return self._latched(_MILESTONE_STATE_PREFIX)

    def record_milestone(self, milestone: str, install_age_bucket: str, resource: dict[str, str]) -> bool:
        """Record an install milestone at most once, ever (compare-and-set across processes)."""
        dimensions = {"install_age_bucket": install_age_bucket, "milestone": milestone}
        return self._record_once_ever(f"{_MILESTONE_STATE_PREFIX}{milestone}", MILESTONE_METRIC, dimensions, resource)

    # ---- v5 signals ----
    def recorded_features(self) -> frozenset[str]:
        return self._latched(_FEATURE_STATE_PREFIX)

    def record_feature_adoption(self, feature: str, days_bucket: str, resource: dict[str, str]) -> bool:
        """Record a feature's first use at most once per install, ever (same latch as milestones)."""
        dimensions = {"days_since_install_bucket": days_bucket, "feature": feature}
        return self._record_once_ever(f"{_FEATURE_STATE_PREFIX}{feature}", FEATURE_ADOPTION_METRIC, dimensions, resource)

    def record_counter_once_per_day(self, metric_name: str, dimensions: dict[str, str], resource: dict[str, str]) -> bool:
        """Count at most once per UTC day per dimension set, whatever the surface (``surface`` is
        attribution of the first one that day). One state row per dimension set, overwritten daily."""
        self._validate_counter(metric_name, dimensions, resource)
        now = _utc_now()
        today = now.date().isoformat()
        key = f"{_DAILY_ONCE_STATE_PREFIX}{metric_name}:" + _compact_json(
            {k: v for k, v in dimensions.items() if k != "surface"})
        return self._record_latched_counter(key, today, metric_name, dimensions, resource, today, daily=True)
    # ---- end v5 signals ----

    def _latched(self, prefix: str) -> frozenset[str]:
        with self._connection() as connection:
            rows = connection.read(
                "SELECT key FROM telemetry_state WHERE key LIKE ?", (f"{prefix}%",)
            ).fetchall()
        return frozenset(row["key"][len(prefix):] for row in rows)

    def _record_once_ever(
        self, state_key: str, metric_name: str, dimensions: dict[str, str], resource: dict[str, str],
    ) -> bool:
        self._validate_counter(metric_name, dimensions, resource)
        now = _utc_now()
        return self._record_latched_counter(
            state_key, _isoformat(now), metric_name, dimensions, resource, now.date().isoformat()
        )

    def _record_latched_counter(
        self, state_key: str, stamp: str, metric_name: str, dimensions: dict[str, str],
        resource: dict[str, str], period_start: str, *, daily: bool = False,
    ) -> bool:
        # All statements run under the batch's per-home writer lock. Test the old latch
        # before updating it, so only the winning batch creates identity/increments.
        predicate = "NOT EXISTS (SELECT 1 FROM telemetry_state WHERE key = ?"
        guard_params = (state_key,)
        if daily:
            predicate += " AND value = ?"
            guard_params += (stamp,)
        predicate += ")"
        counter_sql, counter_params = self._counter_statement(
            metric_name, dimensions, resource, period_start
        )
        counter_sql = counter_sql.replace(
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
            f"SELECT ?, ?, ?, ?, ?, ?, ?, ?, 0 WHERE {predicate}",
        )
        latch_sql = "INSERT INTO telemetry_state(key, value) VALUES (?, ?) ON CONFLICT(key)"
        latch_sql += (" DO UPDATE SET value = excluded.value WHERE telemetry_state.value != excluded.value"
                      if daily else " DO NOTHING")
        with self._connection() as connection:
            results = connection.exec_batch([
                ("INSERT INTO telemetry_state(key, value) SELECT 'install_id', ? WHERE " + predicate
                 + " ON CONFLICT(key) DO NOTHING", (str(uuid.uuid4()), *guard_params)),
                (counter_sql, (*counter_params, *guard_params)),
                (latch_sql, (state_key, stamp)),
            ])
        return bool(results[-1].rowcount)

    @staticmethod
    def _validate_counter(
        metric_name: str, dimensions: dict[str, str], resource: dict[str, str]
    ) -> None:
        if metric_name not in COUNTER_METRICS:
            raise ValueError(f"Unsupported shared metric: {metric_name}")
        if not counter_dimensions_are_valid(metric_name, dimensions):
            raise ValueError(f"Unsupported dimensions for shared metric: {metric_name}")
        if not client_resource_is_valid(resource):
            raise ValueError("Unsupported shared-metrics client resource")

    @staticmethod
    def _counter_statement(
        metric_name: str, dimensions: dict[str, str], resource: dict[str, str],
        period_start: str, amount: int = 1,
    ) -> tuple[str, tuple]:
        return (
            _INCREMENT_COUNTER_SQL,
            (
                period_start, metric_name, *(resource[column] for column in _RESOURCE_COLUMNS),
                _compact_json(dimensions), amount,
            ),
        )

    @classmethod
    def _record_counter_in_transaction(
        cls,
        connection: AuroraConnection,
        metric_name: str,
        dimensions: dict[str, str],
        resource: dict[str, str],
        period_start: str,
        amount: int = 1,
    ) -> None:
        connection.execute(*cls._counter_statement(metric_name, dimensions, resource, period_start, amount))

    def create_and_export_package(self) -> list[Path]:
        """Commit every pending delta package (one per period), then export the outbox."""
        with self._connection() as connection:
            row = connection.read(_PENDING_PERIOD_COUNT_SQL).fetchone()
        for _ in range(int(row["period_count"]) if row is not None else 0):
            if self._create_package() is None:
                break
        return self._export_and_prune()

    def _run_pending(self, pending: list, busy_timeout_ms: int = _BUSY_TIMEOUT_MS) -> None:
        """Commit statement runs and individual rollups without a retained HTTP transaction.

        Consume acknowledged prefixes so later contention or uncertain replies cannot
        replay already committed counters. Each rollup's state and counters remain atomic.
        """
        with self._connection(busy_timeout_ms=busy_timeout_ms) as connection:
            while pending:
                count = 1 if callable(pending[0]) else next(
                    (i for i, item in enumerate(pending) if callable(item)), len(pending)
                )
                try:
                    if callable(pending[0]):
                        pending[0](connection)
                    else:
                        connection.exec_batch(pending[:count])
                except StoreUnavailable as exc:
                    if "locked" not in str(exc) and "busy" not in str(exc):
                        # This unit may have committed. Never put it back in the queue.
                        del pending[:count]
                    raise
                del pending[:count]

    def _write_or_defer(self, write: Callable[[AuroraConnection], None] | tuple[str, tuple]) -> None:
        """Run queued atomic units in order without a retained HTTP transaction.

        A busy unit and its unattempted suffix stay queued for the next write or exit.
        A unit with an uncertain outcome is dropped, never replayed. Adjacent plain
        counter statements commit together in one stateless request.
        """
        with self._deferred_lock:
            pending, self._deferred = [*self._deferred, write], []
        try:
            self._run_pending(pending)
        except StoreUnavailable as exc:
            busy = "locked" in str(exc) or "busy" in str(exc)
            with self._deferred_lock:
                # A failure that is not contention drops only this write: the earlier ones stay queued.
                self._deferred = [*pending, *self._deferred][-_DEFERRED_WRITES_MAX:]
                register, self._drain_at_exit = not self._drain_at_exit, True
            if register:
                atexit.register(self.drain_deferred)
                with _DEFERRING_STORES_LOCK:
                    _DEFERRING_STORES.append(self)
            if not busy:
                raise

    def drain_deferred(self, busy_timeout_ms: int = _SCHEMA_BUSY_TIMEOUT_MS) -> None:
        """Write the deferred writes (process exit / export waits longer than the user's path does)."""
        with self._deferred_lock:
            pending, self._deferred = self._deferred, []
        if not pending:
            return
        try:
            self._run_pending(pending, busy_timeout_ms)
        except Exception as exc:
            if isinstance(exc, StoreUnavailable) and ("locked" in str(exc) or "busy" in str(exc)):
                with self._deferred_lock:  # still contended: keep them for the next write or exit drain
                    self._deferred = [*pending, *self._deferred][-_DEFERRED_WRITES_MAX:]
                return
            logger.warning("Unable to write %d deferred shared-metrics updates", len(pending), exc_info=True)

    def create_and_export_package_if_due(self) -> list[Path]:
        """Create pending packages at most once per UTC day, then export them."""
        self.drain_deferred(_BUSY_TIMEOUT_MS)
        self._create_pending_packages_if_due()
        return self._export_and_prune()

    def _export_and_prune(self) -> list[Path]:
        exported = self._export_pending_packages()
        try:
            self._prune_expired_history()
        except Exception:
            logger.warning("Unable to prune expired shared-metrics history", exc_info=True)
        return exported

    def counter_snapshot(self) -> list[dict[str, Any]]:
        """Return cumulative counters for focused tests and local inspection."""
        with self._connection() as connection:
            rows = connection.read(
                """
                SELECT period_start, metric_name, hermes_version, os_family, architecture,
                    install_method, dimensions_json, value, packaged_value
                FROM counter_aggregates
                ORDER BY period_start, hermes_version, os_family, architecture, install_method,
                    metric_name, dimensions_json
                """
            ).fetchall()
        return [
            {
                "period_start": row["period_start"], "metric_name": row["metric_name"],
                "resource": _row_resource(row), "dimensions": json.loads(row["dimensions_json"]),
                "value": row["value"], "packaged_value": row["packaged_value"],
            }
            for row in rows
        ]

    @contextmanager
    def _connection(
        self, *, busy_timeout_ms: int = _BUSY_TIMEOUT_MS
    ) -> Iterator[AuroraConnection]:
        with admission(self._home) if self._live else nullcontext():
            # Retained objects must reselect before every acquisition. Once selected,
            # a removed receipt cannot return this object to SQLite.
            if self._live:
                self._primary = live_config(self.database_path, home=self._home) or self._primary
            if self._primary is None:
                raise StoreUnavailable("Local shared metrics storage is retired; activate Aurora primary for this profile")
            connection = AuroraConnection(self._primary)
            try:
                with connection:
                    yield connection
            finally:
                connection.close()

    @contextmanager
    def _write(self, *, busy_timeout_ms: int = _BUSY_TIMEOUT_MS) -> Iterator[AuroraConnection]:
        """A connection inside one write transaction."""
        with self._connection(busy_timeout_ms=busy_timeout_ms) as connection:
            with write_txn(connection):
                yield connection

    def _ensure_schema(self) -> None:
        # CP migrations own the PostgreSQL tables, indexes and additive columns.
        # Local v1 DDL is only a SQLite import concern, not a live-home upgrade.
        # Observe the winning marker in the same cut; never overwrite an unknown
        # version or retain a transaction across HTTP requests during startup.
        with self._connection() as connection:
            results = connection.exec_batch([
                ("INSERT INTO telemetry_state(key, value) VALUES ('schema_version', ?)"
                 " ON CONFLICT(key) DO NOTHING", (_STORE_SCHEMA_VERSION,)),
                ("SELECT value FROM telemetry_state WHERE key = 'schema_version'", ()),
            ])
            schema_row = results[-1].fetchone()
            schema_version = str(schema_row["value"]) if schema_row is not None else None
            if schema_version != _STORE_SCHEMA_VERSION:
                raise RuntimeError(
                    f"Unsupported shared-metrics store schema version: {schema_version}"
                )

    def _install_id(self, connection: AuroraConnection) -> str:
        query = "SELECT value FROM telemetry_state WHERE key = 'install_id'"
        row = connection.execute(query).fetchone()
        if row is None:
            connection.execute(
                "INSERT OR IGNORE INTO telemetry_state(key, value) VALUES ('install_id', ?)",
                (str(uuid.uuid4()),),
            )
            row = connection.execute(query).fetchone()
        if row is None:
            raise RuntimeError("Unable to create the shared-metrics install identity")
        return str(row["value"])

    @staticmethod
    def _parse_state_timestamp(value: Any) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return None if parsed.tzinfo is None else parsed.astimezone(UTC)

    def _create_pending_packages_if_due(self) -> None:
        self._create_packages(_utc_now(), daily=True)

    def _create_package(self) -> dict[str, Any] | None:
        packages = self._create_packages(_utc_now(), daily=False)
        return packages[0] if packages else None

    def _create_packages(self, now: datetime, *, daily: bool) -> list[dict[str, Any]]:
        # Observe a complete pending cut, reduce outside the DB, and publish only if
        # every observed counter is still current. Only acknowledged CAS misses retry.
        pending_sql = ("SELECT * FROM counter_aggregates WHERE value > packaged_value "
                       "ORDER BY period_start, hermes_version, os_family, architecture, "
                       "install_method, metric_name, dimensions_json")
        for _ in range(8):
            with self._connection() as connection:
                observed = connection.exec_batch([
                    (pending_sql, ()),
                    ("SELECT value FROM telemetry_state WHERE key='install_id'", ()),
                    ("SELECT 1 FROM package_outbox WHERE substr(created_at, 1, 10) >= ? LIMIT 1",
                     (now.date().isoformat(),)),
                ], read_only=True)
                rows = observed[0].fetchall()
                if not rows or (daily and observed[2].fetchone() is not None):
                    return []
                identity = observed[1].fetchone()
                install_id = str(identity['value']) if identity is not None else str(uuid.uuid4())
                groups: dict[tuple, list] = {}
                for row in rows:
                    key = (row['period_start'], *(row[c] for c in _RESOURCE_COLUMNS))
                    groups.setdefault(key, []).append(row)
                packages, settled = [], []
                for key, group in groups.items():
                    if not key[0]:
                        break
                    resource = _row_resource(group[0])
                    if not client_resource_is_valid(resource):
                        raise ValueError("Unsupported shared-metrics client resource")
                    period = datetime.fromisoformat(str(key[0])).replace(tzinfo=UTC)
                    metrics = self._package_metrics(group)
                    settled.extend(group)
                    if metrics:
                        packages.append({
                            'schema_version': _PACKAGE_SCHEMA_VERSION,
                            'package_id': str(uuid.uuid4()), 'install_id': install_id,
                            'period_start': _isoformat(period),
                            'period_end': _isoformat(period + timedelta(days=1)),
                            'generated_at': _isoformat(now), 'resource': resource, 'metrics': metrics,
                        })
                        if not daily:
                            break
                if not settled:
                    return []
                predicate = "(SELECT COUNT(*) FROM counter_aggregates WHERE value > packaged_value) = ?"
                params: list = [len(rows)]
                for row in rows:
                    predicate += (" AND EXISTS (SELECT 1 FROM counter_aggregates WHERE period_start=?"
                                  " AND metric_name=? AND hermes_version=? AND os_family=?"
                                  " AND architecture=? AND install_method=? AND dimensions_json=?"
                                  " AND value=? AND packaged_value=?)")
                    params.extend(row[c] for c in ('period_start', 'metric_name', *_RESOURCE_COLUMNS,
                                                   'dimensions_json', 'value', 'packaged_value'))
                if identity is None:
                    predicate += " AND NOT EXISTS (SELECT 1 FROM telemetry_state WHERE key='install_id')"
                else:
                    predicate += " AND EXISTS (SELECT 1 FROM telemetry_state WHERE key='install_id' AND value=?)"
                    params.append(install_id)
                if daily:
                    predicate += (" AND NOT EXISTS (SELECT 1 FROM package_outbox"
                                  " WHERE substr(created_at, 1, 10) >= ?)")
                    params.append(now.date().isoformat())
                # This transient marker is created and removed inside the same batch.
                # It freezes the CAS decision while the guarded updates change its inputs.
                token = str(uuid.uuid4())
                statements = [("INSERT INTO telemetry_state(key,value) SELECT '_package_plan', ? WHERE "
                               + predicate + " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (token, *params))]
                guard = "EXISTS (SELECT 1 FROM telemetry_state WHERE key='_package_plan' AND value=?)"
                if packages:
                    statements.append(("INSERT INTO telemetry_state(key,value) SELECT 'install_id', ? WHERE "
                                       + guard + " ON CONFLICT(key) DO NOTHING", (install_id, token)))
                for payload in packages:
                    statements.extend([
                        ("INSERT INTO package_outbox(package_id,period_start,period_end,payload_json,created_at)"
                         " SELECT ?,?,?,?,? WHERE " + guard,
                         (payload['package_id'], payload['period_start'], payload['period_end'],
                          _compact_json(payload), payload['generated_at'], token)),
                        ("INSERT INTO consent_marks(name,stamp) SELECT 'data', ? WHERE " + guard
                         + " ON CONFLICT(name) DO UPDATE SET stamp=MAX(consent_marks.stamp,excluded.stamp)",
                         (payload['period_end'], token)),
                    ])
                for row in settled:
                    statements.append((
                        "UPDATE counter_aggregates SET packaged_value=value WHERE period_start=?"
                        " AND metric_name=? AND hermes_version=? AND os_family=? AND architecture=?"
                        " AND install_method=? AND dimensions_json=? AND " + guard,
                        (*(row[c] for c in ('period_start', 'metric_name', *_RESOURCE_COLUMNS,
                                            'dimensions_json')), token)))
                statements.append(("DELETE FROM telemetry_state WHERE key='_package_plan' AND value=?", (token,)))
                results = connection.exec_batch(statements)
            if results[0].rowcount:
                return packages
        raise StoreUnavailable("shared metrics package contention")

    @classmethod
    def _package_metrics(cls, rows: list[Row]) -> list[dict[str, Any]]:
        """Package rows, merging rows a re-bucket folded onto the same dimensions into one metric."""
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            metric = cls._package_metric(row)
            if metric is None:
                continue
            key = (metric["name"], _compact_json(metric["dimensions"]))
            if key in merged:
                merged[key]["value"] += metric["value"]
            else:
                merged[key] = metric
        return list(merged.values())

    @staticmethod
    def _package_metric(row: Row) -> dict[str, Any] | None:
        metric_name = str(row["metric_name"])
        dimensions = json.loads(row["dimensions_json"])
        # An unknown field set is tamper evidence and fails closed (must-not-be-exported). A known
        # shape whose values fell out of the contract was recorded by an earlier build or catalog
        # (#133017): re-bucket it inside the closed enum, or leave the row out when its field has no
        # bucket, rather than abort the whole period's package. Either way no stale value leaves.
        if not isinstance(dimensions, dict) or not counter_dimensions_shape_is_known(metric_name, dimensions):
            raise ValueError(f"Unsupported dimensions for shared metric: {metric_name}")
        if not counter_dimensions_are_valid(metric_name, dimensions):
            conformed = conform_counter_dimensions(metric_name, dimensions)
            if conformed is None:
                logger.info("Shared-metric %s row holds a retired value with no bucket; not packaged", metric_name)
                return None
            logger.info(
                "Shared-metric %s row drifted out of the contract since it was recorded; "
                "packaged with bucketed dimensions %s", metric_name, _compact_json(conformed),
            )
            dimensions = conformed
        return {
            "name": metric_name, "type": "counter", "dimensions": dimensions,
            "value": row["value"] - row["packaged_value"],
        }

    def _export_pending_packages(self) -> list[Path]:
        with self._connection() as connection:
            rows = connection.read(
                "SELECT package_id, payload_json FROM package_outbox"
                " WHERE exported_at IS NULL ORDER BY created_at, package_id"
            ).fetchall()

        exported: list[Path] = []
        for row in rows:
            package_id = str(row["package_id"])
            path = self.outbox_directory / f"{package_id}.json"
            atomic_json_write(
                path, json.loads(row["payload_json"]), indent=None, separators=(",", ":"),
                sort_keys=True, mode=0o600,
            )
            with self._connection() as connection:
                connection.exec_one(
                    "UPDATE package_outbox SET exported_at = ?"
                    " WHERE package_id = ? AND exported_at IS NULL",
                    (_isoformat(_utc_now()), package_id),
                )
            exported.append(path)
        return exported

    def _prune_expired_history(self, *, now: datetime | None = None) -> None:
        """Remove exported local history after the bounded retention window."""
        cutoff = (now or _utc_now()) - timedelta(days=_LOCAL_HISTORY_RETENTION_DAYS)
        cutoff_timestamp = _isoformat(cutoff)
        with self._connection() as connection:
            rows = connection.read(
                "SELECT package_id FROM package_outbox"
                " WHERE exported_at IS NOT NULL AND exported_at < ?"
                " ORDER BY exported_at, package_id",
                (cutoff_timestamp,),
            ).fetchall()

        removable_package_ids: list[str] = []
        for row in rows:
            package_id = str(row["package_id"])
            try:
                (self.outbox_directory / f"{package_id}.json").unlink(missing_ok=True)
                removable_package_ids.append(package_id)
            except OSError:
                logger.warning(
                    "Unable to prune expired shared-metrics package %s", package_id, exc_info=True
                )

        # The complete cleanup plan is known before acquiring the database. Execute it
        # atomically in one request, retaining the scope writer lock but no HTTP tx handle.
        statements: list[tuple[str, tuple]] = [(
            "UPDATE package_outbox SET payload_json = ''"
            " WHERE exported_at IS NOT NULL AND send_state IN ('sent', 'rejected')"
            " AND payload_json != ''", (),
        )]
        statements.extend((
            "DELETE FROM package_outbox"
            " WHERE package_id = ? AND exported_at IS NOT NULL AND exported_at < ?",
            (package_id, cutoff_timestamp),
        ) for package_id in removable_package_ids)
        statements.append((
            """
                DELETE FROM counter_aggregates
                WHERE period_start < ? AND value = packaged_value AND NOT EXISTS (
                    SELECT 1 FROM package_outbox WHERE exported_at IS NULL
                      AND substr(package_outbox.period_start, 1, 10)
                          = counter_aggregates.period_start
                )
                """,
            (cutoff.date().isoformat(),),
        ))
        with self._connection() as connection:
            connection.exec_batch(statements)