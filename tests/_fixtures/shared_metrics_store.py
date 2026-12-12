"""Local SQL oracle for metrics contracts; never imported by production."""
import sqlite3
from persistence.core.errors import StoreUnavailable
from contextlib import contextmanager
from hermes_cli.observability import shared_metrics as metrics


def add_column_if_missing(connection, table, column, ddl):
    connection.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


class _OracleConnection(sqlite3.Connection):
    # Match the standalone observation API without changing SQLite transaction semantics.
    def read(self, sql, parameters=()):
        return self.execute(sql, parameters)

    def exec_one(self, sql, parameters=()):
        return self.exec_batch([(sql, parameters)])[0]

    def exec_batch(self, statements, *, read_only=False):
        # Use the original SQLite writer boundary as the atomic-batch oracle.
        if not read_only and not self.in_transaction:
            self.execute("BEGIN IMMEDIATE")
        return [self.execute(sql, parameters) for sql, parameters in statements]


class SharedMetricsStore(metrics.SharedMetricsStore):
    @contextmanager
    def _connection(self, *, busy_timeout_ms=metrics._BUSY_TIMEOUT_MS):
        metrics._ensure_private(self.database_path, 0o600)
        connection = sqlite3.connect(self.database_path, timeout=busy_timeout_ms / 1000, factory=_OracleConnection)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            with connection:
                yield connection
        except sqlite3.OperationalError as exc:
            raise StoreUnavailable(str(exc)) from exc
        finally:
            connection.close()

    @contextmanager
    def _write(self, *, busy_timeout_ms=metrics._BUSY_TIMEOUT_MS):
        # Retained-transaction oracle only; production has no such boundary.
        with self._connection(busy_timeout_ms=busy_timeout_ms) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()

    @classmethod
    def _record_counter_in_transaction(cls, connection, metric_name, dimensions, resource, period_start, amount=1):
        connection.execute(*cls._counter_statement(metric_name, dimensions, resource, period_start, amount))

    def _install_id(self, connection):
        query = "SELECT value FROM telemetry_state WHERE key = 'install_id'"
        row = connection.execute(query).fetchone()
        if row is None:
            connection.execute(
                "INSERT OR IGNORE INTO telemetry_state(key, value) VALUES ('install_id', ?)",
                (str(metrics.uuid.uuid4()),),
            )
            row = connection.execute(query).fetchone()
        return str(row["value"])

    def _ensure_schema(self) -> None:
            # Serialize first-run creation and upgrades across Hermes processes.
            with self._write(busy_timeout_ms=metrics._SCHEMA_BUSY_TIMEOUT_MS) as connection:
                connection.execute(metrics._CREATE_TELEMETRY_STATE_SQL)
                schema_row = connection.execute(
                    "SELECT value FROM telemetry_state WHERE key = 'schema_version'"
                ).fetchone()
                schema_version = str(schema_row["value"]) if schema_row is not None else None
                if schema_version == "1":
                    for statement in metrics._MIGRATE_V1_SQL:
                        connection.execute(statement)
                    schema_version = metrics._STORE_SCHEMA_VERSION
                if schema_version is not None and schema_version != metrics._STORE_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unsupported shared-metrics store schema version: {schema_version}"
                    )
                connection.execute(metrics._CREATE_COUNTER_AGGREGATES_SQL)
                connection.execute(metrics._CREATE_PACKAGE_OUTBOX_SQL)
                # Send bookkeeping columns are ADDITIVE and nullable; the schema version is
                # deliberately NOT bumped because the check above raises on unknown versions,
                # so a bump would hard-fail an older Hermes (second profile, rollback) sharing
                # the database. Old readers select named columns, never ``SELECT *``.
                existing = {
                    str(row["name"])
                    for row in connection.execute("PRAGMA table_info(package_outbox)")
                }
                for column, declaration in metrics._SEND_COLUMNS:
                    if column not in existing:
                        add_column_if_missing(connection, "package_outbox", column, f"{column} {declaration}")
                for statement in metrics._CREATE_CONSENT_TABLES_SQL:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO telemetry_state(key, value) VALUES ('schema_version', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (metrics._STORE_SCHEMA_VERSION,),
                )