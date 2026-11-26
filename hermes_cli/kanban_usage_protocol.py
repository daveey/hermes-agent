"""Persistent board-writer downgrade fence for the v2 usage protocol. [daveey]

The connection's revision is not accounting proof. True source summaries require
an identical validated local seal and complete conserved source inventory. Remote
ingress remains closed until exact-row authenticated validation is installed.
No production bootstrap is enabled by this file. Migration is monotone: old code
has no UDF and cannot execute through this store.
"""
import sqlite3


def register(conn: sqlite3.Connection, *, upgrade: bool = True) -> None:
    """Install genuine writer functions and validate fences; observers never migrate."""
    conn.create_function('hermes_usage_protocol', 0, lambda: 2)
    from hermes_cli.kanban_usage_summary_guard import source_authorized
    conn.create_function('hermes_usage_summary_authorized', 6, lambda *row: source_authorized(conn, *row))
    # Canonical schema caching can skip migration on reopen. Check the installed
    # fence here too, before any claim/result operation can run.
    present = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'usage_protocol2_*'"))
    if present:
        expected = dict(_triggers())
        legacy = dict(_legacy_triggers())
        if upgrade and present.keys() == legacy.keys() and all(_norm(present[k]) == _norm(legacy[k]) for k in present):
            # Explicit known predecessor only: additive upgrade also runs on
            # canonical schema-cache reopen. Unknown/partial definitions refuse.
            conn.execute('SAVEPOINT usage_prebegin_upgrade')
            try:
                for name, sql in expected.items():
                    _trigger(conn, name, sql)
                conn.execute('RELEASE usage_prebegin_upgrade')
            except BaseException:
                conn.execute('ROLLBACK TO usage_prebegin_upgrade')
                conn.execute('RELEASE usage_prebegin_upgrade')
                raise
        elif present.keys() != expected.keys() or any(_norm(present[k]) != _norm(expected[k]) for k in present):
            raise sqlite3.DatabaseError('usage_protocol_schema_unknown')


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Canonical additive migration; deliberately no rollback/drop API."""
    # Unsynced/rebuilt legacy tables may lack either transport identity column.
    # Both are referenced by persistent guards; NULL never authorizes a final.
    columns = {row[1] for row in conn.execute('PRAGMA table_info(task_events)')}
    for name in ('uid', 'origin_gateway'):
        if name not in columns:
            conn.execute(f'ALTER TABLE task_events ADD COLUMN {name} TEXT')
    for name, sql in _triggers():
        _trigger(conn, name, sql)
    from hermes_cli.kanban_usage_ingress_schema import ensure
    ensure(conn)


def _triggers():
    yield from _legacy_triggers()
    for action in ('INSERT', 'UPDATE'):
        name = 'usage_protocol2_prebegin_' + action.lower()
        yield name, f"""CREATE TRIGGER {name} BEFORE {action} ON task_events
            WHEN NEW.kind='worker_result' AND EXISTS (
                SELECT 1 FROM task_events e WHERE e.task_id=NEW.task_id AND e.run_id=NEW.run_id
                AND e.kind='usage_worker_reserved' AND json_valid(e.payload)
                AND json_type(e.payload,'$.required_protocol') IS NOT NULL)
            BEGIN
                SELECT CASE WHEN json_valid(NEW.payload) IS NOT 1 OR
                    NOT ((json_type(NEW.payload,'$.usage_final') IS 'false'
                          AND json_type(NEW.payload,'$.usage_no_turn') IS 'false') OR
                         (json_type(NEW.payload,'$.usage_final') IS 'true'
                          AND hermes_usage_summary_authorized(NEW.uid,NEW.task_id,NEW.run_id,NEW.kind,NEW.payload,NEW.origin_gateway) IS 1))
                    THEN RAISE(ABORT,'usage required reservation needs cumulative seal') END;
            END"""
    yield from _intent_triggers()


def _intent_triggers():
    protected = "(old.kind='usage_execution_unknown' OR (old.kind='usage_worker_reserved' AND json_valid(old.payload) AND json_type(old.payload,'$.required_protocol') IS NOT NULL))"
    changed = '(old.task_id IS NOT NEW.task_id OR old.run_id IS NOT NEW.run_id OR old.kind IS NOT NEW.kind OR old.payload IS NOT NEW.payload OR (old.uid IS NOT NULL AND old.uid IS NOT NEW.uid) OR (old.origin_gateway IS NOT NULL AND old.origin_gateway IS NOT NEW.origin_gateway))'
    for action in ('INSERT', 'UPDATE', 'DELETE'):
        name = 'usage_protocol2_intent_' + action.lower()
        if action == 'INSERT':
            condition = f'EXISTS (SELECT 1 FROM task_events old WHERE (old.id=NEW.id OR old.uid=NEW.uid) AND {protected} AND {changed})'
        elif action == 'UPDATE':
            condition = protected + ' AND ' + changed
        else:
            condition = protected
        yield name, f"CREATE TRIGGER {name} BEFORE {action} ON task_events WHEN {condition} BEGIN SELECT RAISE(ABORT,'usage required intent immutable'); END"


def _legacy_triggers():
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
