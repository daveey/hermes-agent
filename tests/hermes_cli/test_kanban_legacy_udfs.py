"""Regression test for legacy usage_protocol2 SQLite triggers in kanban.db."""

from __future__ import annotations

from hermes_cli import kanban_db_connect as kbc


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
