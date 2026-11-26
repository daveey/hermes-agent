"""Persistent board-writer downgrade fence for the v2 usage protocol. [daveey]

The connection's revision is not accounting proof. True source summaries require
an identical validated local seal and complete conserved source inventory. Remote
ingress remains closed until exact-row authenticated validation is installed.
No production bootstrap is enabled by this file. Migration is monotone: old code
has no UDF and cannot execute through this store.
"""
import sqlite3


def register(conn: sqlite3.Connection) -> None:
    conn.create_function('hermes_usage_protocol', 0, lambda: 2)
    from hermes_cli.kanban_usage_summary_guard import source_authorized
    conn.create_function('hermes_usage_summary_authorized', 6, lambda *row: source_authorized(conn, *row))
    # Canonical schema caching can skip migration on reopen. Check the installed
    # fence here too, before any claim/result operation can run.
    present = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'usage_protocol2_*'"))
    if present:
        expected = dict(_triggers())
        if present.keys() != expected.keys() or any(_norm(present[k]) != _norm(expected[k]) for k in present):
            raise sqlite3.DatabaseError('usage_protocol_schema_unknown')


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Canonical additive migration; deliberately no rollback/drop API."""
    # Unsynced canonical boards have not installed sync's optional UID column.
    # The exact-row guard must compile there too; NULL never authorizes a final.
    if 'uid' not in {row[1] for row in conn.execute('PRAGMA table_info(task_events)')}:
        conn.execute('ALTER TABLE task_events ADD COLUMN uid TEXT')
    for name, sql in _triggers():
        _trigger(conn, name, sql)
    from hermes_cli.kanban_usage_ingress_schema import ensure
    ensure(conn)


def _triggers():
    protocol = "SELECT CASE WHEN typeof(hermes_usage_protocol()) != 'integer' OR hermes_usage_protocol() != 2 THEN RAISE(ABORT,'usage protocol 2 required') END;"
    changes = (
        ('tasks', 'INSERT'),
        ('tasks', 'UPDATE OF status,current_run_id,claim_lock,claim_expires,worker_pid'),
        ('task_runs', 'INSERT'), ('task_runs', 'UPDATE'),
    )
    for index, (table, action) in enumerate(changes):
        yield (f'usage_protocol2_writer_{index}',
               f'CREATE TRIGGER usage_protocol2_writer_{index} BEFORE {action} ON {table} BEGIN {protocol} END')
    for action in ('INSERT', 'UPDATE'):
        yield (f'usage_protocol2_result_{action.lower()}', f"""CREATE TRIGGER usage_protocol2_result_{action.lower()}
            BEFORE {action} ON task_events WHEN NEW.kind='worker_result'
            BEGIN {protocol}
                SELECT CASE WHEN json_valid(NEW.payload) THEN CASE
                    WHEN json_type(NEW.payload,'$.usage_final')='true'
                      AND (json_type(NEW.payload,'$.usage_seal')='object' OR EXISTS(
                        SELECT 1 FROM task_events e WHERE e.task_id=NEW.task_id AND e.run_id=NEW.run_id
                        AND e.kind='usage_execution_started'))
                      AND hermes_usage_summary_authorized(NEW.uid,NEW.task_id,NEW.run_id,NEW.kind,NEW.payload,NEW.origin_gateway) != 1
                    THEN RAISE(ABORT,'usage cumulative seal required') END END;
            END""")


def _trigger(conn, name, sql):
    old = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
    if old is None:
        conn.execute(sql)
    elif _norm(old[0]) != _norm(sql):
        raise sqlite3.DatabaseError('usage_protocol_schema_unknown')


def _norm(sql):
    return ' '.join((sql or '').split())
