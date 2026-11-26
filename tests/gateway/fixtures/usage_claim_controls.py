"""Actual claims after an isolated released/missing-result shape, no live data."""
from contextlib import closing
import json
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_db_sync import pop_claim_deferral


def released_claim_controls(home):
    # The managed launch fixture had an unsynced claim followed by UID staging.
    # No Board server exists here: test canonical claims, not synced lease grants.
    config = json.loads((home / 'config.yaml').read_text())
    config['kanban']['sync'] = {'enabled': False}
    config['kanban']['usage_accounting'] = {'mode': 'observe'}
    (home / 'config.yaml').write_text(json.dumps(config))
    with closing(connect(board='owned')) as conn:
        task, run, uid = conn.execute('SELECT task_id,id,uid FROM task_runs ORDER BY id DESC LIMIT 1').fetchone()
        wires = list(conn.execute('SELECT uid,kind,payload FROM task_events WHERE run_id=? ORDER BY id', (run,)))
        count = conn.execute('SELECT count(*) FROM task_runs').fetchone()[0]
        with kb.write_txn(conn):
            # Captured shape is continued/released with no result from the rebound
            # writer. Only lifecycle fixture state changes; no usage/debt mutation.
            conn.execute("UPDATE task_runs SET status='continued',outcome='continued',ended_at=? WHERE id=?", (int(time.time()), run))
            conn.execute("UPDATE tasks SET status='ready',current_run_id=NULL,claim_lock=NULL,worker_pid=NULL WHERE id=?", (task,))
        assert kb.claim_task(conn, task) is None
        assert pop_claim_deferral(task) == 'usage_accounting_pending'
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (task,))
        assert kb.claim_review_task(conn, task) is None
        assert pop_claim_deferral(task) == 'usage_accounting_pending'
        assert conn.execute('SELECT count(*) FROM task_runs').fetchone()[0] == count
        assert conn.execute('SELECT uid FROM task_runs WHERE id=?', (run,)).fetchone()[0] == uid
        assert list(conn.execute('SELECT uid,kind,payload FROM task_events WHERE run_id=? ORDER BY id', (run,))) == wires
        neighbor = kb.create_task(conn, title='independent healthy accounting control', assignee='default')
        assert kb.claim_task(conn, neighbor) is not None
        parent = kb.create_task(conn, title='independent unfinished dependency', assignee='default')
        held = kb.create_task(conn, title='independent parent control', assignee='default', parents=[parent])
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (held,))
        assert kb.claim_task(conn, held) is None
        assert kb.get_task(conn, held).status == 'todo'
    return dict(ready_refused=True, review_refused=True, no_new_target_run=True,
                original_wires_preserved=True, healthy_claimed=True, independent_hold_preserved=True)
