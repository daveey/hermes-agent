"""Event retention never discards required accounting custody. [daveey]"""
import sqlite3


def gc_events(conn: sqlite3.Connection, *, older_than_seconds: int = 30 * 24 * 3600) -> int:
    """Prune terminal events, including transient progress on required-v2 tasks.

    Intent immutability is also a maintenance eligibility rule. Skipping only the
    protected row would discard its request/seal dependencies; attempting its
    deletion would abort pruning for every independent ordinary task. Heartbeat
    and progress rows carry no accounting/authority witness and retain the normal
    cutoff even on protected tasks; witness compaction is not implemented.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_containment_terminal import parent_status_sql
    cutoff = int(kb.time.time()) - kb._retention_seconds(older_than_seconds)
    with kb.write_txn(conn):
        cur = conn.execute(
            "DELETE FROM task_events WHERE created_at < ? AND kind NOT IN ('decomposed', 'origin_intent_recorded', "
            "'contained', 'containment_released', 'containment_closed') "
            "AND (kind IN ('heartbeat', 'progress') OR task_id NOT IN (SELECT task_id FROM task_events WHERE kind='usage_execution_unknown' OR "
            "(kind='usage_worker_reserved' AND json_valid(payload) AND json_type(payload,'$.required_protocol') IS NOT NULL))) "
            f"AND task_id IN (SELECT id FROM tasks WHERE {parent_status_sql(conn)} IN ('done', 'archived'))", (cutoff,),
        )
    return int(cur.rowcount or 0)
