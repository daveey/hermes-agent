"""Online cron handoff: stop admissions, drain naturally, fence retained SQLite writers.

No service signals or FD-absence assumptions. Durable SQLite triggers protect old
connections too. A failed import leaves the source fenced for explicit retry.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack
from pathlib import Path

from cron.storage import migrate_cron
from cron.storage.config import primary_config
from cron.storage.connection import Connection
from cron.storage.fence import activity

ERROR = "cron handoff: source writes fenced"


def _trigger(table, operation):
    name = f"hermes_cron_frozen_{table}_{operation.lower()}"
    return name, (f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                  f"BEGIN SELECT RAISE(ABORT, '{ERROR}'); END")


def _open(stack, path):
    # mode=rw is essential: absent optional originals must never be synthesized.
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
    stack.callback(conn.close)
    conn.execute("BEGIN IMMEDIATE")
    stack.callback(conn.rollback)
    return conn


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _assert_frozen(home):
    with ExitStack() as stack:
        for filename, tables in migrate_cron.STORES.items():
            path = home / "cron" / filename
            if not path.exists() and filename != "executions.db":
                continue
            conn = _open(stack, path)
            existing = _tables(conn)
            for table in existing & tables.keys():
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    name, sql = _trigger(table, operation)
                    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                    if not row or row[0] != sql:
                        raise RuntimeError(f"missing or conflicting source fence: {name}")


def prepare(home):
    """One bounded drain observation; rerun if active work remains, without signals."""
    home = Path(home).expanduser().resolve()
    with activity(home, exclusive=True) as admitted:
        if not admitted:
            return {"phase": "draining", "active": 1, "reason": "source activity lease"}
        return _prepare(home)


def _prepare(home):
    with ExitStack() as stack:
        execution = _open(stack, home / "cron" / "executions.db")
        admission = ("CREATE TRIGGER hermes_cron_no_admission BEFORE INSERT ON executions "
                     f"BEGIN SELECT RAISE(ABORT, '{ERROR}'); END")
        row = execution.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                                "AND name='hermes_cron_no_admission'").fetchone()
        if row and row[0] != admission:
            raise RuntimeError("conflicting source admission fence")
        if row is None:
            execution.execute(admission)
        execution.commit()
    with ExitStack() as stack:
        stores = {}
        for filename in migrate_cron.STORES:
            path = home / "cron" / filename
            if path.exists() or filename == "executions.db":
                stores[filename] = _open(stack, path)
        active = stores["executions.db"].execute(
            "SELECT COUNT(*) FROM executions WHERE status NOT IN "
            "('completed','failed','unknown','cancelled','missed')").fetchone()[0]
        # Terminal send status precedes execution/job write-back. Leases fence
        # upgraded drainers; durable queued outcomes also catch failed bookkeeping
        # or a pre-upgrade caller in that gap. Never replay a send to repair these.
        active += stores["executions.db"].execute(
            "SELECT COUNT(*) FROM executions WHERE delivery_outcome='queued'").fetchone()[0]
        jobs_path = home / "cron" / "jobs.json"
        if jobs_path.exists():
            jobs = json.loads(jobs_path.read_text(encoding="utf-8-sig"))["jobs"]
            active += sum(job.get("last_status") == "delivery_queued" for job in jobs)
        deliveries = stores.get("deliveries.db")
        if deliveries is not None and "deliveries" in _tables(deliveries):
            active += deliveries.execute(
                "SELECT COUNT(*) FROM deliveries WHERE status NOT IN "
                "('delivered','failed','unknown','suppressed')").fetchone()[0]
        if active:
            return {"phase": "draining", "active": active}
        for filename, conn in stores.items():
            for table in _tables(conn) & migrate_cron.STORES[filename].keys():
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    name, sql = _trigger(table, operation)
                    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                    if row and row[0] != sql:
                        raise RuntimeError(f"conflicting source fence: {name}")
                    if row is None:
                        conn.execute(sql)
        _publish(home, {"version": 1, "home": str(home), "phase": "frozen"},
                 filename="cron-source-fenced.json")
        for conn in stores.values():
            conn.commit()
    _assert_frozen(home)
    return {"phase": "frozen", "active": 0}


def _publish(home, receipt, *, filename="cron-aurora-primary.json"):
    fd, temporary = tempfile.mkstemp(prefix=".cron-activation-", dir=home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, home / filename)
        directory = os.open(home, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _source_manifest(home):
    """All source values, schemas and absences, independent of WAL placement.

    Retain physical no-write fences within each observation/import, but permit a
    natural checkpoint between retries only when this frozen logical cut agrees.
    """
    before = migrate_cron.stamps(home)
    manifest = {}
    with ExitStack() as stack:
        for filename, tables in migrate_cron.STORES.items():
            path = home / "cron" / filename
            if not path.exists():
                if filename == "executions.db":
                    raise RuntimeError("missing required source executions.db")
                manifest[filename] = None
                continue
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            stack.callback(conn.close)
            conn.execute("BEGIN")
            values = {}
            for table, keys in tables.items():
                columns = tuple(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))
                if not columns:
                    values[table] = None
                    continue
                if any(not column.replace("_", "").isalnum() for column in columns):
                    raise RuntimeError(f"invalid source schema {table}")
                rows = migrate_cron.row_map(conn.execute(f'SELECT {",".join(columns)} FROM {table}'), columns, keys)
                values[table] = {"columns": list(columns), "count": len(rows),
                                 "sha256": migrate_cron.fingerprint(rows)}
            manifest[filename] = values
    if migrate_cron.data_fence(before) != migrate_cron.data_fence(migrate_cron.stamps(home)):
        raise RuntimeError("source data_fence changed during logical verification; retry")
    return manifest


def activate(home, *, connection_factory=Connection):
    """Import and mandatory catch-up; pending receipt refuses live CP admissions."""
    home = Path(home).expanduser().resolve()
    config = primary_config(home)
    if config is None:
        raise RuntimeError("select HERMES_AURORA_CRON=1 for this operator process")
    # A persistent lock serializes operators, including recovery of a pending receipt.
    import fcntl
    with (home / ".cron-handoff.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with activity(home, exclusive=True) as admitted:
            if not admitted:
                raise RuntimeError("source activity still in flight; retry activation")
            return _activate(home, config, connection_factory)


def _activate(home, config, connection_factory):
    _assert_frozen(home)
    source = _source_manifest(home)
    receipt_path = home / "cron-aurora-primary.json"
    if receipt_path.exists():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
        if receipt.get("scope") != config.scope or receipt.get("phase") != "catching-up":
            raise RuntimeError("existing receipt is not this pending handoff; refusing overwrite")
        if receipt.get("source_manifest") != source:
            raise RuntimeError("frozen source logical values/schema/absence changed; refusing recovery")
    else:
        initial = migrate_cron.migrate(home, apply=True, source_quiesced=True,
                                       connection_factory=connection_factory)
        if _source_manifest(home) != source:
            raise RuntimeError("frozen source logical values changed during initial import")
        receipt = {"version": 1, "scope": config.scope, "phase": "catching-up", "initial": initial,
                   "source_manifest": source}
        _publish(home, receipt)
    catch_up = migrate_cron.migrate(home, apply=True, source_quiesced=True, catch_up=True,
                                    connection_factory=connection_factory)
    _assert_frozen(home)
    if _source_manifest(home) != source:
        raise RuntimeError("frozen source logical values/schema/absence changed; refusing ready receipt")
    receipt = receipt | {"phase": "ready", "catch_up": catch_up,
                         "verified_source_stamps": migrate_cron.stamps(home)}
    _publish(home, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("action", choices=("prepare", "activate"))
    args = parser.parse_args()
    print(json.dumps(prepare(args.home) if args.action == "prepare" else activate(args.home), indent=2))


if __name__ == "__main__":
    main()
