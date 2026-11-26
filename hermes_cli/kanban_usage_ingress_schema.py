"""Local append-only accounting retry obligations; never receipt authority. [daveey]"""
import sqlite3


def definitions():
    yield 'usage_sync_retained', '''CREATE TABLE usage_sync_retained (
        origin TEXT NOT NULL, event_uid TEXT NOT NULL, wire_digest TEXT NOT NULL,
        task_id TEXT NOT NULL, run_uid TEXT, wire TEXT NOT NULL, reason TEXT NOT NULL
        CHECK(reason IN ('dependency','conflict','invalid')), observed_at INTEGER NOT NULL,
        PRIMARY KEY(origin,event_uid,wire_digest))'''
    yield 'usage_sync_replayed', '''CREATE TABLE usage_sync_replayed (
        origin TEXT NOT NULL, event_uid TEXT NOT NULL, wire_digest TEXT NOT NULL,
        applied_uid TEXT NOT NULL, applied_digest TEXT NOT NULL, replayed_at INTEGER NOT NULL,
        PRIMARY KEY(origin,event_uid,wire_digest), FOREIGN KEY(origin,event_uid,wire_digest)
        REFERENCES usage_sync_retained(origin,event_uid,wire_digest))'''
    for table in ('usage_sync_retained', 'usage_sync_replayed'):
        for action in ('UPDATE', 'DELETE'):
            name = f'{table}_{action.lower()}'
            yield name, f"CREATE TRIGGER {name} BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT,'usage retention immutable'); END"
        name = f'{table}_insert'
        columns = ('task_id','run_uid','wire','reason','observed_at') if table == 'usage_sync_retained' else ('applied_uid','applied_digest','replayed_at')
        changed = ' OR '.join(f'old.{c} IS NOT NEW.{c}' for c in columns)
        yield name, f"""CREATE TRIGGER {name} BEFORE INSERT ON {table} BEGIN
            SELECT CASE WHEN typeof(hermes_usage_protocol()) != 'integer' OR hermes_usage_protocol() != 2
            THEN RAISE(ABORT,'usage protocol 2 required') END;
            SELECT CASE WHEN EXISTS (SELECT 1 FROM {table} old WHERE old.origin=NEW.origin
              AND old.event_uid=NEW.event_uid AND old.wire_digest=NEW.wire_digest AND ({changed}))
            THEN RAISE(ABORT,'usage retention immutable') END; END"""


def ensure(conn):
    for name, sql in definitions():
        old = conn.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
        if old is None:
            conn.execute(sql)
        elif ' '.join(old[0].split()) != ' '.join(sql.split()):
            raise sqlite3.DatabaseError('usage_retention_schema_unknown')


def pending(conn, task):
    # Old/unsynced stores need no new read-side schema mutation.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_sync_retained'").fetchone():
        return []
    return [tuple(r) for r in conn.execute('''SELECT r.origin,r.event_uid,r.wire_digest,r.reason
        FROM usage_sync_retained r LEFT JOIN usage_sync_replayed p
        USING(origin,event_uid,wire_digest) WHERE (r.task_id=? OR json_extract(r.wire,'$.fields.task_id')=?)
        AND p.event_uid IS NULL''', (task, task))]


def has_dependencies(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_sync_retained'").fetchone():
        return False
    return conn.execute('''SELECT 1 FROM usage_sync_retained r LEFT JOIN usage_sync_replayed p
        USING(origin,event_uid,wire_digest) WHERE r.reason='dependency' AND p.event_uid IS NULL LIMIT 1''').fetchone() is not None
