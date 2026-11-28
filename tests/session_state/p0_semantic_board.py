"""Real disposable-board materialization of the immutable P0 manifest. [daveey]

Only installation identity, source clocks and request-provider I/O are injected.
No card selector, graph hydration, observation or status classifier is replaced.
Canonical ActionStore/provider composition is covered by the companion mods suite.
"""
from copy import deepcopy
import json

from hermes_cli import kanban_db as kb
from hermes_session_state_collect import collect
from hermes_session_state_requests import register_request_provider
from tests.hermes_state.session_state_v2_fixtures import load_scenarios, materialize_case

DATA = load_scenarios()


def seed_card(conn, row, *, now, age=None, episodes=()):
    tid = kb.create_task(conn, title=row['title'], assignee='worker', session_id=row.get('session_id'))
    conn.execute('UPDATE tasks SET id=?,status=?,block_kind=?,human_request=?,created_at=? WHERE id=?',
                 (row['id'], row['status'], row.get('block_kind'), json.dumps(row.get('human_request')),
                  now - 900, tid))
    conn.execute('UPDATE task_events SET task_id=?,created_at=? WHERE task_id=?', (row['id'], now - 900, tid))
    for index, episode in enumerate(episodes or [row['status']]):
        kind = {'triage': 'status', 'ready': 'unblocked', 'done': 'completed',
                'running': 'status'}.get(episode, episode)
        at = now - age if age is not None else now - (len(episodes or [row['status']]) - index) * 60
        payload = {'status': episode, 'awaiting': row.get('awaiting')}
        conn.execute('INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,?,?,?)',
                     (row['id'], kind, json.dumps(payload), at))
    conn.commit()
    return row['id']


def seed_replica(case, root, clock, monkeypatch):
    from hermes_cli import kanban_chat_links as links, kanban_session_activity as activity
    from hermes_cli import kanban_sync_client as sync
    from hermes_cli.kanban_db_connect import connect

    path = root / 'kanban/sync-shadow/default.db'
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        row = case['card']
        seed_card(conn, row, now=clock.now)
        conn.execute('ALTER TABLE tasks ADD COLUMN created_on TEXT')
        conn.execute('UPDATE tasks SET created_on=? WHERE id=?', (row['gateway'], row['id']))
        conn.execute('CREATE TABLE task_chat_links (uid TEXT, task_id TEXT, chat_gateway TEXT, '
                     'chat_profile TEXT, chat_session TEXT, kind TEXT, released INTEGER, created_at INTEGER)')
        conn.execute('INSERT INTO task_chat_links VALUES (?,?,?,?,?,?,0,?)',
                     ('p0-link', row['id'], DATA['identity']['gateway'], 'default',
                      DATA['identity']['session_id'], 'created', clock.now - 1000))
        conn.execute('CREATE TABLE IF NOT EXISTS kanban_sync_state (pulled_at REAL)')
        conn.execute('INSERT INTO kanban_sync_state(pulled_at) VALUES (?)', (row['replica_synced_at'],))
        conn.commit()
    finally:
        conn.close()

    def listing(ids=None, statuses=(), stale_ok=False):
        return links.replica_cards(ids, DATA['identity']['gateway'], statuses,
                                   replicas=[('default', path)], profile='default', origin_cards=[],
                                   now=clock.now, stale_ok=stale_ok)

    monkeypatch.setattr(activity, '_remote_cards', listing)
    monkeypatch.setattr(sync, 'shadow_path', lambda board: path)
    return path


def prepare(case, db, board, store, clock, registry, kanban_root, monkeypatch):
    import time
    from hermes_cli import kanban_origin, kanban_execution_observations as keo
    from tools.process_registry import ProcessSession

    case = materialize_case(case, DATA)
    clock.now = DATA['now']
    monkeypatch.setattr(time, 'time', clock)
    monkeypatch.setattr(kanban_origin, 'gateway_names', lambda: (DATA['identity']['gateway'],))
    monkeypatch.setattr(keo, 'local_scope', lambda: (DATA['identity']['gateway'], 'default'))
    sid = DATA['identity']['session_id']
    db.create_session(sid, source='desktop')
    db.append_message(sid, role='user', content='Complete the fixture work.')
    display = None
    if case.get('turn') == 'failed':
        from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
        display = FAILED_TURN_DISPLAY_KIND
    db.append_message(sid, role='assistant', content='The turn failed.' if display else 'Verified all checks pass.',
                      display_kind=display)
    row = case.get('card')
    path = None
    if row and row.get('remote'):
        path = seed_replica(case, kanban_root, clock, monkeypatch)
    elif row:
        seed_card(board, row, now=clock.now, age=case.get('triage_age_s'), episodes=case.get('episodes', ()))
        if case.get('producer'):
            seed_card(board, case['producer'], now=clock.now)
            board.execute('INSERT INTO task_links(parent_id,child_id) VALUES (?,?)',
                          (case['producer']['id'], row['id']))
            board.commit()
    runtime = case.get('runtime', {})
    if runtime.get('kind') == 'subagent':
        db.create_session(runtime['id'], source='subagent', parent_session_id=sid)
        db.set_session_title(runtime['id'], runtime['title'])
    elif runtime.get('kind') == 'process':
        proc = ProcessSession(id=runtime['id'], command=runtime['title'], task_id='default',
                              parent_session_id=sid, session_key=sid, started_at=clock.now - 60)
        registry._running[proc.id] = proc
    requests = []
    if row and row.get('human_request'):
        requests.append({'requestId': 'p0-' + case['id'], 'revision': 1, 'state': 'open',
            'owner': {'gatewayId': DATA['identity']['gateway'], 'profile': 'default', 'storedSessionId': sid},
            'aliases': [{'type': 'kanban', 'id': row['id'], 'board': 'default',
                         'gatewayId': DATA['identity']['gateway'], 'profile': 'default'}],
            'choices': [{'id': c['value'], 'label': c['label']} for c in row['human_request']['choices']]})
    dispose = register_request_provider('p0-semantic', lambda context: deepcopy(requests))
    return sid, path, dispose


def projection(state):
    """Named semantic contract, not a digest or a second classification."""
    return {'header': {k: state['header'][k] for k in ('status', 'colour', 'stripe', 'counts', 'pips')},
            'rows': {section: [{k: row[k] for k in ('kind', 'wait_kind', 'last_wait_kind', 'attention') if k in row}
                               for row in rows] for section, rows in state['sections'].items()},
            'cards': [{k: card.get(k) for k in ('lifecycle', 'section', 'blocked_on', 'red',
                                              'wait_kind', 'last_wait_kind', 'linked')}
                      for card in state['cards'].values()],
            'asks': len(state['asks']), 'session_mode': state['session']['mode']}


def trace(db, board, sid, state, replica):
    return {'inputs': collect(db, sid), 'board_events': [tuple(r) for r in board.execute(
        'SELECT task_id,kind,payload,created_at FROM task_events ORDER BY id')],
        'board': str(board.execute('PRAGMA database_list').fetchone()[2]),
        'replica': str(replica) if replica else None, 'actual': state, 'projection': projection(state)}
