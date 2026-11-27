"""Use the established real dispatcher probe with only staged bootstrap enabled."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

import kanban_owner_probe as probe
from local_recovery_probe import daemon


def staged_daemon(root, home, env, **kwargs):
    return daemon(root, home, env, barrier=True, fixture='usage_protocol_daemon.py')


original_popen = probe.subprocess.Popen


def stage_then_spawn(*args, **kwargs):
    if 'hermes_cli.kanban_worker_client' in args[0]:
        from hermes_cli import kanban_db_sync as sync
        from hermes_cli.kanban_db_connect import connect
        home = Path(os.environ['HERMES_HOME'])
        config = json.loads((home / 'config.yaml').read_text())
        config['kanban']['sync'] = {'enabled': True}
        config['kanban']['usage_protocol'] = 2
        (home / 'config.yaml').write_text(json.dumps(config))
        with closing(connect(board='owned')) as conn:
            sync.install_or_remove(conn, str(conn.execute('PRAGMA database_list').fetchone()[2]))
    return original_popen(*args, **kwargs)


probe.subprocess.Popen = stage_then_spawn
os.environ['HERMES_DISABLE_LAZY_INSTALLS'] = '1'


probe.daemon = staged_daemon
home = Path(os.environ['HERMES_HOME'])
try:
    probe.main()
except BaseException:
    for path in home.rglob('*.log'):
        print(str(path), path.read_text(errors='replace')[-18000:])
    from hermes_cli.kanban_db_connect import connect
    with closing(connect(board='owned')) as conn:
        print('RUNS', [dict(row) for row in conn.execute('SELECT * FROM task_runs')])
        print('EVENTS', [dict(row) for row in conn.execute('SELECT kind,payload FROM task_events')])
    raise
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_usage_accounting import pending
with closing(connect(board='owned')) as conn:
    rows = conn.execute('SELECT kind,payload FROM task_events ORDER BY id').fetchall()
    run = conn.execute('SELECT task_id,id FROM task_runs ORDER BY id DESC LIMIT 1').fetchone()
    results = [json.loads(payload) for kind, payload in rows if kind == 'worker_result']
    result = results[-1] if results else {}
    receipt = dict(adapters=sorted({json.loads(payload)['payload']['adapter'] for kind, payload in rows if kind == 'usage_request_started'}),
                   required_reservations=sum(kind == 'usage_worker_reserved' and json.loads(payload).get('required_protocol') == 2 for kind, payload in rows),
                   starts=sum(kind == 'usage_execution_started' for kind, _ in rows),
                   requests=sum(kind == 'usage_request_started' for kind, _ in rows),
                   closes=sum(kind == 'usage_execution_closed' for kind, _ in rows),
                   usage_final=result.get('usage_final'), partial_pending=bool(pending(conn, run[0])))
with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as conn:
    receipt['runtime_receipts'] = conn.execute("SELECT count(*) FROM worker_receipts WHERE json_extract(result_json, '$.protocol')=2").fetchone()[0]
(home / 'usage-socket-receipt.json').write_text(json.dumps(receipt))
