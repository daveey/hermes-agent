"""Regression tests for legacy SQLite trigger UDFs in kanban.db."""

from __future__ import annotations

from tests._fixtures.kanban_sqlite import local_kanban_oracle
from tests._fixtures.kanban_sqlite import kanban_db_connect as kbc


def test_kanban_connect_handles_legacy_usage_protocol2_triggers(tmp_path):
    """Existing on-disk kanban.db files with usage_protocol2_* triggers referencing
    hermes_usage_protocol() and hermes_usage_summary_authorized(...) must open and
    pass PRAGMA integrity_check without 'no such function' errors."""
    db_path = tmp_path / "kanban.db"
    conn = kbc.connect(db_path=db_path)
    try:
        conn.execute(
            """CREATE TRIGGER usage_protocol2_writer_0 BEFORE INSERT ON tasks BEGIN
                SELECT CASE WHEN typeof(hermes_usage_protocol()) != 'integer'
                    OR hermes_usage_protocol() != 2
                    THEN RAISE(ABORT,'usage protocol 2 required') END;
            END"""
        )
        conn.execute(
            """CREATE TRIGGER usage_protocol2_prebegin_insert BEFORE INSERT ON task_events
            WHEN NEW.kind='worker_result'
            BEGIN
                SELECT CASE WHEN hermes_usage_summary_authorized(
                    NEW.id, NEW.task_id, NEW.run_id, NEW.kind, NEW.payload, ''
                ) IS NOT 1 AND NEW.kind = '__never__'
                    THEN RAISE(ABORT,'usage required reservation needs cumulative seal') END;
            END"""
        )
    finally:
        conn.close()

    # Force a fresh init/integrity_check pass as a newly booted dashboard process would.
    kbc._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kbc._INITIALIZED_FILES.pop(str(db_path.resolve()), None)

    reopened = kbc.connect(db_path=db_path)
    try:
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert reopened.execute("SELECT hermes_usage_protocol()").fetchone()[0] == 2
        assert reopened.execute(
            "SELECT hermes_usage_summary_authorized('u', 't', 'r', 'k', '{}', 'g')"
        ).fetchone()[0] == 0
    finally:
        reopened.close()


def test_kanban_connect_handles_legacy_containment_and_reassessment_triggers(tmp_path):
    """Existing on-disk kanban.db files with pre-Aurora containment_* and
    owner_reassessment_* triggers must survive first-open _migrate_add_optional_columns
    (UPDATE task_events ...) and subsequent task/event/link mutations."""
    db_path = tmp_path / "kanban.db"
    conn = kbc.connect(db_path=db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS containment_canonical_receipts (uid TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS owner_reassessment_canonical_receipts (uid TEXT PRIMARY KEY);

            CREATE TRIGGER containment_task_delete BEFORE DELETE ON tasks
            WHEN kanban_containment_held(OLD.id)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_task_update BEFORE UPDATE OF status, current_run_id, completed_at ON tasks
            WHEN kanban_containment_held(OLD.id)
              AND NOT kanban_containment_sync_task(OLD.id)
              AND NOT kanban_containment_write(OLD.id)
              AND NOT kanban_containment_terminal(OLD.id)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_edge_insert BEFORE INSERT ON task_links
            WHEN (kanban_containment_held(NEW.parent_id) OR kanban_containment_held(NEW.child_id))
              AND NOT kanban_containment_sync_edge(NEW.parent_id, NEW.child_id)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_event_insert BEFORE INSERT ON task_events
            WHEN NEW.kind IN ('contained','containment_released','containment_closed')
              AND NOT kanban_containment_write(NEW.task_id)
              AND NOT kanban_containment_terminal(NEW.task_id)
              AND NOT kanban_containment_sync_event(NEW.id, NEW.task_id, NEW.kind, NEW.payload)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_event_delete BEFORE DELETE ON task_events
            WHEN OLD.kind IN ('contained','containment_released','containment_closed')
              AND NOT kanban_containment_delete(OLD.task_id)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_event_update BEFORE UPDATE ON task_events
            WHEN (OLD.kind IN ('contained','containment_released','containment_closed')
               OR NEW.kind IN ('contained','containment_released','containment_closed'))
              AND NOT kanban_containment_sync_event(NEW.id, NEW.task_id, NEW.kind, NEW.payload)
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER containment_cache_insert BEFORE INSERT ON containment_canonical_receipts
            WHEN NOT kanban_containment_cache_write()
            BEGIN SELECT RAISE(ABORT,'containment_pending'); END;

            CREATE TRIGGER owner_reassessment_canonical_receipts_insert
            BEFORE INSERT ON owner_reassessment_canonical_receipts
            WHEN NOT kanban_owner_reassessment_cache_write()
            BEGIN SELECT RAISE(ABORT,'owner reassessment canonical receipt is immutable'); END;
            """
        )
    finally:
        conn.close()

    # Evict cache so connect() runs _init_if_needed -> _migrate_add_optional_columns -> UPDATE task_events.
    kbc._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kbc._INITIALIZED_FILES.pop(str(db_path.resolve()), None)

    reopened = kbc.connect(db_path=db_path)
    try:
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        reopened.execute(
            "INSERT INTO tasks (id, title, status, created_at) VALUES ('t_leg_1', 'Legacy 1', 'ready', 1)"
        )
        reopened.execute(
            "INSERT INTO tasks (id, title, status, created_at) VALUES ('t_leg_2', 'Legacy 2', 'todo', 1)"
        )
        reopened.execute("INSERT INTO task_links (parent_id, child_id) VALUES ('t_leg_1', 't_leg_2')")
        reopened.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES ('t_leg_1', 'contained', '{}', 1)"
        )
        reopened.execute("UPDATE tasks SET status = 'archived' WHERE id = 't_leg_1'")
        reopened.execute("UPDATE task_events SET payload = '{\"ok\":1}' WHERE task_id = 't_leg_1'")
        reopened.execute("DELETE FROM task_events WHERE task_id = 't_leg_1'")
        reopened.execute("INSERT INTO containment_canonical_receipts (uid) VALUES ('u1')")
        reopened.execute("INSERT INTO owner_reassessment_canonical_receipts (uid) VALUES ('u2')")
    finally:
        reopened.close()
