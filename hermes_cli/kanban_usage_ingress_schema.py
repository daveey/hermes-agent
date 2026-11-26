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
    yield 'usage_sync_diagnoses', '''CREATE TABLE usage_sync_diagnoses (
        origin TEXT NOT NULL, event_uid TEXT NOT NULL, wire_digest TEXT NOT NULL,
        reason TEXT NOT NULL CHECK(reason IN ('conflict','invalid')), observed_at INTEGER NOT NULL,
        PRIMARY KEY(origin,event_uid,wire_digest,reason), FOREIGN KEY(origin,event_uid,wire_digest)
        REFERENCES usage_sync_retained(origin,event_uid,wire_digest))'''
    for table in ('usage_sync_retained', 'usage_sync_replayed', 'usage_sync_diagnoses'):
        for action in ('UPDATE', 'DELETE'):
            name = f'{table}_{action.lower()}'
            yield name, f"CREATE TRIGGER {name} BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT,'usage retention immutable'); END"
        name = f'{table}_insert'
        columns = {'usage_sync_retained': ('task_id','run_uid','wire','reason','observed_at'),
                   'usage_sync_replayed': ('applied_uid','applied_digest','replayed_at'),
                   'usage_sync_diagnoses': ('observed_at',)}[table]
        changed = ' OR '.join(f'old.{c} IS NOT NEW.{c}' for c in columns)
        key = ' AND old.reason=NEW.reason' if table == 'usage_sync_diagnoses' else ''
        yield name, f"""CREATE TRIGGER {name} BEFORE INSERT ON {table} BEGIN
            SELECT CASE WHEN typeof(hermes_usage_protocol()) != 'integer' OR hermes_usage_protocol() != 2
            THEN RAISE(ABORT,'usage protocol 2 required') END;
            SELECT CASE WHEN EXISTS (SELECT 1 FROM {table} old WHERE old.origin=NEW.origin
              AND old.event_uid=NEW.event_uid AND old.wire_digest=NEW.wire_digest{key} AND ({changed}))
            THEN RAISE(ABORT,'usage retention immutable') END; END"""


def ensure(conn):
    for name, sql in definitions():
        old = conn.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
        if old is None:
            conn.execute(sql)
        elif ' '.join(old[0].split()) != ' '.join(sql.split()):
            raise sqlite3.DatabaseError('usage_retention_schema_unknown')


def unresolved(conn, task=None):
    # Old/unsynced stores need no new read-side schema mutation.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_sync_retained'").fetchone():
        return
    import json
    from hermes_cli.kanban_db_sync import RemoteChange
    from hermes_cli.kanban_usage_ingress import _existing, classify
    where = ' WHERE r.task_id=? OR json_extract(r.wire,\'$.fields.task_id\')=?' if task is not None else ''
    rows = conn.execute('''SELECT r.origin,r.event_uid,r.wire_digest,r.wire,r.reason,p.event_uid
        FROM usage_sync_retained r LEFT JOIN usage_sync_replayed p
        USING(origin,event_uid,wire_digest)''' + where, (task, task) if task is not None else ()).fetchall()
    for origin, uid, wd, wire, reason, marker in rows:
        diagnosis = conn.execute('SELECT reason FROM usage_sync_diagnoses WHERE origin=? AND event_uid=? AND wire_digest=? LIMIT 1',
                                 (origin, uid, wd)).fetchone()
        if diagnosis:
            reason = diagnosis[0]
        if reason == 'dependency' and marker:
            change = RemoteChange(**json.loads(wire))
            if (_existing(conn, change, json.loads(change.fields['payload'])) == 'duplicate'
                    and classify(conn, change, check_existing=False)[0] is None):
                continue
        yield origin, uid, wd, wire, reason


def pending(conn, task):
    return [(origin, uid, wd, reason) for origin, uid, wd, _, reason in unresolved(conn, task)]


def has_dependencies(conn):
    return any(row[4] == 'dependency' for row in unresolved(conn))


def diagnose(conn, key, reason, observed):
    if conn.execute('SELECT 1 FROM usage_sync_diagnoses WHERE origin=? AND event_uid=? AND wire_digest=? AND reason=?',
                    (*key, reason)).fetchone() is None:
        conn.execute('INSERT INTO usage_sync_diagnoses VALUES(?,?,?,?,?)', (*key, reason, observed))
