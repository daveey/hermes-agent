"""Fault-injected actual managed worker: rc1 before rebound result publication."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import hermes_bootstrap  # same PM bootstrap as the real exec entry
from contextlib import closing
import json
import os
import sqlite3

from gateway import session_kanban
from agent import managed_worker

original = session_kanban._record_worker_result


def interrupted(context, *args, **kwargs):
    with closing(sqlite3.connect(Path(context['db']).as_uri() + '?mode=ro', uri=True)) as conn:
        rows = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound' ORDER BY id",
                            (context['task_id'], context['run_id'])).fetchall()
    if len(rows) >= 2 and json.loads(rows[-1][0]).get('pid') == os.getpid():
        (Path(os.environ['HERMES_HOME']) / 'missing-result-fault.json').write_text(json.dumps({'pid': os.getpid(), 'exit_code': 1}))
        os._exit(1)
    return original(context, *args, **kwargs)


session_kanban._record_worker_result = interrupted
raise SystemExit(managed_worker.main())
