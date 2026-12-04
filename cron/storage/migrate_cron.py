"""One-shot scoped cron import. Default ROLLBACK; never overwrite conflicting rows.

Run with reviewed core root on PYTHONPATH. --apply requires --source-quiesced.
This tool does not quiesce processes: the operator must prove that separately.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from cron.storage.config import live_primary_config, primary_config
from cron.storage.connection import Connection

STORES = {
    "executions.db": {"executions": ("id",), "cron_incidents": ("id",)},
    "notepad.db": {"cron_notepad": ("job_id", "key")},
    "deliveries.db": {"deliveries": ("execution_id",), "delivery_tombstones": ("execution_id",)},
}


def stamps(home):
    result = {}
    for filename in STORES:
        for suffix in ("", "-wal", "-shm"):
            path = home / "cron" / (filename + suffix)
            try:
                stat = path.stat()
                result[path.name] = [stat.st_size, stat.st_mtime_ns]
            except FileNotFoundError:
                result[path.name] = None
    return result


def data_fence(raw):
    # Readonly SQLite may materialize EMPTY WAL/SHM. SHM is reader coordination only.
    return {name: (None if name.endswith("-wal") and (value is None or value[0] == 0) else value)
            for name, value in raw.items() if not name.endswith("-shm")}


def fingerprint(rows):
    payload = json.dumps(sorted(rows.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def row_map(rows, columns, keys):
    indices = [columns.index(key) for key in keys]
    result = {}
    for row in rows:
        value = tuple(row)
        key = tuple(value[i] for i in indices)
        if None in key or key in result:
            raise RuntimeError("NULL or duplicate source/destination key")
        result[key] = value
    return result


def destination(conn, spec):
    return {table: row_map(conn.execute(f'SELECT {",".join(columns)} FROM {table}').fetchall(), columns, keys)
            for table, (columns, keys, _rows) in spec.items()}


def catch_up_source(source_rows, original):
    # A pruned terminal key is still authoritative: table-local ON CONFLICT
    # cannot stop an old pending row from resurrecting it in deliveries.
    tombstones = source_rows["delivery_tombstones"].keys() | original["delivery_tombstones"].keys()
    retained = {key: row for key, row in source_rows["deliveries"].items() if key not in tombstones}
    return source_rows | {"deliveries": retained}


def terminal_delivery_keys(rows, columns):
    return {key for key, values in rows.items()
            if dict(zip(columns, values))["status"] in {"delivered", "unknown", "suppressed", "failed"}}


def terminal_receipts(source_rows, spec, retained_terminal):
    # Terminal payloads not yet pruned carry the same no-replay evidence as
    # tombstones. Compact them during catch-up too, rather than retaining a
    # conflicting pending destination copy until source retention runs.
    receipts = {key: row for key, row in source_rows["delivery_tombstones"].items() if key not in retained_terminal}
    for key, values in source_rows["deliveries"].items():
        row = dict(zip(spec["deliveries"][0], values))
        if key not in retained_terminal and row["status"] in {"delivered", "unknown", "suppressed", "failed"}:
            receipt = {"execution_id": row["execution_id"], "terminal_status": row["status"],
                       "finished_at": row["finished_at"]}
            receipts.setdefault(key, tuple(receipt[column] for column in spec["delivery_tombstones"][0]))
    return source_rows | {"delivery_tombstones": receipts}


def insert_rows(conn, spec, source_rows):
    for table, (columns, _keys, _rows) in spec.items():
        sql = f'INSERT INTO {table} ({",".join(columns)}) VALUES ({",".join("?" for _ in columns)}) ON CONFLICT DO NOTHING'
        values = list(source_rows[table].values())
        for start in range(0, len(values), 100):
            conn.executemany(sql, values[start:start + 100])


def reconcile_deliveries(conn, source_rows, original, retained_terminal):
    # A terminal receipt is monotonic, even if the initial import copied the
    # pending row before the old source writer finished/pruned it. Match normal
    # queue retention: keep the receipt, remove the obsolete payload atomically.
    tombstones = source_rows["delivery_tombstones"].keys() | original["delivery_tombstones"].keys()
    obsolete = (original["deliveries"].keys() & tombstones) - retained_terminal
    keys = sorted(obsolete)
    for start in range(0, len(keys), 100):
        conn.executemany("DELETE FROM deliveries WHERE execution_id=?", keys[start:start + 100])
    return original | {"deliveries": {key: row for key, row in original["deliveries"].items()
                                      if key not in obsolete}}


def migrate(home, *, apply=False, source_quiesced=False, catch_up=False, connection_factory=Connection):
    if apply and not source_quiesced:
        raise RuntimeError("apply requires verified source quiescence")
    home = Path(home).resolve()
    config = live_primary_config(home, importing=True) if catch_up else primary_config(home)
    if config is None:
        raise RuntimeError("Aurora primary is not selected for the source home")
    before = stamps(home)
    spec = {}
    absent = []
    absent_tables = []
    with ExitStack() as stack:
        conn = connection_factory(config)
        stack.callback(conn.close)
        for filename, tables in STORES.items():
            path = home / "cron" / filename
            if filename != "executions.db" and not path.exists():
                absent.append(filename)
                for table, keys in tables.items():
                    columns = tuple(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))
                    if not columns:
                        raise RuntimeError(f"absent destination schema {table}")
                    spec[table] = (columns, keys, {})
                continue
            local = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            stack.callback(local.close)
            local.execute("BEGIN")
            for table, keys in tables.items():
                columns = tuple(row[1] for row in local.execute(f"PRAGMA table_info({table})"))
                if not columns and table != "executions":
                    absent_tables.append(table)
                    columns = tuple(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))
                    if not columns:
                        raise RuntimeError(f"absent destination schema {table}")
                    spec[table] = (columns, keys, {})
                    continue
                if not columns or any(not c.replace("_", "").isalnum() for c in columns):
                    raise RuntimeError(f"invalid or absent source table {table}")
                rows = row_map(local.execute(f'SELECT {",".join(columns)} FROM {table}'), columns, keys)
                spec[table] = (columns, keys, rows)
        for table, (columns, _keys, _rows) in spec.items():
            remote_columns = tuple(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))
            if columns != remote_columns:
                raise RuntimeError(f"schema mismatch {table}")
        original = destination(conn, spec)
        retained = original
        source_rows = {table: rows for table, (_columns, _keys, rows) in spec.items()}
        if catch_up:
            retained_terminal = terminal_delivery_keys(original["deliveries"], spec["deliveries"][0])
            source_rows = terminal_receipts(source_rows, spec, retained_terminal)
            source_rows = catch_up_source(source_rows, original)
            retained = reconcile_deliveries(conn, source_rows, original, retained_terminal)
        tombstoned_deliveries = len(spec["deliveries"][2]) - len(source_rows["deliveries"])
        insert_rows(conn, spec, source_rows)
        # After activation Aurora owns existing keys: retain newer values and extra rows.
        expected = ({table: rows | retained[table] for table, rows in source_rows.items()}
                    if catch_up else source_rows)
        if destination(conn, spec) != expected:
            raise RuntimeError("key/count/value parity failed; refusing conflicting or extra destination rows")
        after_reads = stamps(home)
        if data_fence(before) != data_fence(after_reads):
            raise RuntimeError("source changed during import; rolling back")
        if apply:
            conn.commit()
        else:
            conn.rollback()
        # Fresh transaction proves committed state or exact rollback, not merely uncommitted parity.
        actual = destination(conn, spec)
        if actual != (expected if apply else original):
            raise RuntimeError("fresh transaction commit/rollback verification failed")
        conn.rollback()
    after = stamps(home)
    if data_fence(before) != data_fence(after):
        raise RuntimeError("source changed before final verification; DO NOT activate")
    return {
        "mode": "apply" if apply else "rollback", "scope": config.scope,
        "absent": absent, "absent_tables": absent_tables, "catch_up": catch_up,
        "tombstoned_deliveries": tombstoned_deliveries,
        "reconciled_deliveries": len(original["deliveries"]) - len(retained["deliveries"]),
        "retained_conflicts": {table: sum(key in original[table] and original[table][key] != row
                                          for key, row in rows.items())
                               for table, rows in source_rows.items()},
        "tables": {table: {"count": len(rows), "sha256": fingerprint(rows)} for table, rows in expected.items()},
        "before": before, "after": after, "parity": "keys/counts/all-values", "fresh_transaction_verified": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--source-quiesced", action="store_true")
    parser.add_argument("--catch-up", action="store_true", help="after activation, retain authoritative destination values")
    args = parser.parse_args()
    print(json.dumps(migrate(args.home, apply=args.apply, source_quiesced=args.source_quiesced,
                             catch_up=args.catch_up), indent=2))


if __name__ == "__main__":
    main()
