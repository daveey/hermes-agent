"""Required-v2 accounting across the real submitter-started successor daemon.

Only opt-in and unsynced-claim UID staging are fixture-specific. Restart,
continuation, adopted processes, sockets and SDK transport remain real.
"""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path

import kanban_restart_continue_probe as probe
from local_recovery_probe import daemon

original_popen = probe.subprocess.Popen


def stop_descendants(processes):
    # A parent-test subreaper owns successor zombies after their launcher exits.
    # They are dead, but this child probe cannot waitpid its ancestor's children.
    import psutil
    for child in processes:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(processes, timeout=10)
    for child in alive:
        if child.status() != psutil.STATUS_ZOMBIE:
            child.kill()
    _, alive = psutil.wait_procs(alive, timeout=10)
    assert all(child.status() == psutil.STATUS_ZOMBIE for child in alive), alive


probe.stop_descendants = stop_descendants


@contextmanager
def staged_daemon(root, home, env, **kwargs):
    with daemon(root, home, env, barrier=True, fixture='usage_protocol_daemon.py') as (proc, desc):
        original_terminate = proc.terminate

        def snapshot_then_terminate():
            snapshot = home / 'usage-before-restart.json'
            if not snapshot.exists():
                import sqlite3
                from hermes_cli.kanban_db_connect import connect
                with closing(connect(board='owned')) as conn:
                    run_uid = conn.execute('SELECT uid FROM task_runs ORDER BY id DESC LIMIT 1').fetchone()[0]
                    wires = [list(row) for row in conn.execute(
                        "SELECT uid,kind,payload FROM task_events WHERE kind LIKE 'usage_%' ORDER BY id")]
                with closing(sqlite3.connect((home / 'state.db').as_uri() + '?mode=ro', uri=True)) as conn:
                    acks = [list(row) for row in conn.execute("SELECT execution_id,sequence,result_json FROM worker_receipts WHERE json_extract(result_json,'$.protocol')=2 ORDER BY execution_id,sequence")]
                snapshot.write_text(json.dumps(dict(run_uid=run_uid, wires=wires, acks=acks)))
            return original_terminate()

        proc.terminate = snapshot_then_terminate
        yield proc, desc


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
probe.daemon = staged_daemon
os.environ['HERMES_DISABLE_LAZY_INSTALLS'] = '1'
home = Path(os.environ['HERMES_HOME'])
if os.environ.get('USAGE_RESTART_MODE') == 'missing_result':
    import io
    original_isolate = probe.isolate_host_policy

    def isolate_with_fault(home):
        result = original_isolate(home)
        fault = str(Path(__file__).parent / 'usage_faults')
        os.environ['PYTHONPATH'] = os.pathsep.join([fault, os.environ['PYTHONPATH']])
        return result

    probe.isolate_host_policy = isolate_with_fault
    original_post = probe.Model.do_POST

    def no_product_completion(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        body = json.loads(raw)
        if any(isinstance(m.get('content'), str) and m['content'].startswith(probe.CONTINUE_PREFIX)
               for m in body.get('messages', []) if m['role'] == 'user'):
            self.server.requests.append(body)
            choice = {'index': 0, 'message': {'role': 'assistant', 'content': 'injected result-writer death'},
                      'finish_reason': 'stop'}
            content_type = 'application/json'
            if body.get('stream'):
                choice['delta'] = choice.pop('message')
                value = ('data: ' + json.dumps({'id': 'missing-result', 'object': 'chat.completion.chunk',
                    'choices': [choice], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})
                    + '\n\ndata: [DONE]\n\n').encode()
                content_type = 'text/event-stream'
            else:
                value = json.dumps({'id': 'missing-result', 'choices': [choice],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(value)))
            self.end_headers()
            self.wfile.write(value)
            return
        self.rfile = io.BytesIO(raw)
        original_post(self)

    probe.Model.do_POST = no_product_completion
try:
    probe.main()
finally:
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_usage_accounting import pending
    with closing(connect(board='owned')) as conn:
        rows = conn.execute('SELECT kind,payload FROM task_events ORDER BY id').fetchall()
        run = conn.execute('SELECT task_id,id FROM task_runs ORDER BY id DESC LIMIT 1').fetchone()
        receipt = dict(events=[(kind, json.loads(payload or '{}')) for kind, payload in rows],
                       pending=bool(pending(conn, run[0])))
        before = json.loads((home / 'usage-before-restart.json').read_text())
        assert conn.execute('SELECT uid FROM task_runs WHERE id=?', (run[1],)).fetchone()[0] == before['run_uid']
        wires = [list(row) for row in conn.execute("SELECT uid,kind,payload FROM task_events WHERE kind LIKE 'usage_%' ORDER BY id")]
        assert before['wires'] and all(wire in wires for wire in before['wires'])
    import sqlite3
    with closing(sqlite3.connect((home / 'state.db').as_uri() + '?mode=ro', uri=True)) as conn:
        acks = [list(row) for row in conn.execute("SELECT execution_id,sequence,result_json FROM worker_receipts WHERE json_extract(result_json,'$.protocol')=2 ORDER BY execution_id,sequence")]
    assert before['acks'] and all(ack in acks for ack in before['acks'])
    receipt['before'] = before
    receipt['wires'] = wires
    receipt['acks'] = acks
    from usage_claim_controls import released_claim_controls
    receipt['claims'] = released_claim_controls(home)
    (home / 'usage-restart-receipt.json').write_text(json.dumps(receipt, indent=2))
    for path in home.rglob('*.log'):
        print(str(path), path.read_text(errors='replace')[-12000:])
