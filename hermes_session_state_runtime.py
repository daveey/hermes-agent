"""Runtime presentation evidence, collected under the state's owning home. [daveey]"""
import json
import logging
import time

from hermes_cli.turn_process_execution_observations import subagent

logger = logging.getLogger(__name__)


def _children(db, parts, now):
    identity = parts['identity']
    rows = db._read_all(
        "SELECT id,title,parent_session_id,started_at,last_activity_at FROM sessions "
        "WHERE parent_session_id IN (SELECT value FROM json_each(?)) "
        "AND source='subagent' AND ended_at IS NULL", (json.dumps(parts['ids']),))
    return [{'id': r['id'], 'title': r['title'] or 'Sub-agent',
             'gateway': identity['gateway'], 'profile': identity['profile'],
             'execution_observations': [subagent(
                 {'child_session_id': r['id'], 'parent_session_id': r['parent_session_id'],
                  'started_at': r['started_at'], 'activity_at': r['last_activity_at'], 'live': True},
                 gateway=identity['gateway'], profile=identity['profile'], now=now)]} for r in rows]


def _processes(db, parts):
    from hermes_state_outcome import _owner_scope
    from hermes_cli.process_session_activity import annotate_background_activity

    identity = parts['identity']
    annotated = {'id': parts['ids'][0], '_lineage_ids': parts['ids'], 'profile': identity['profile']}
    with _owner_scope(db):
        annotate_background_activity([annotated])
    details = {p['id']: p for p in annotated.get('background_processes') or []}
    result = []
    for obs in annotated.get('execution_observations') or []:
        own = obs.get('identity') or {}
        if own.get('kind') != 'process':
            continue
        wid = own.get('work_id')
        if wid not in {p['id'].removeprefix('process:') for p in parts['processes']}:
            continue
        result.append({'id': wid or 'process-unknown', 'work_id': wid,
                       'title': details.get(wid, {}).get('command') or 'Background process',
                       'gateway': own.get('gateway'), 'profile': own.get('profile'),
                       'execution_observations': [obs]})
    return result


def collect_runtime(db, parts):
    """Keep failed inventory distinct from no work; missing proof is an explicit unknown row."""
    out, errors = {}, {}
    for kind, reader in (('subagent', lambda: _children(db, parts, time.time())),
                         ('process', lambda: _processes(db, parts))):
        try:
            rows = reader()
        except Exception as exc:  # health: allow BLE001 -- reader failure must withdraw runtime authority
            logger.warning('SessionState runtime %s unavailable', kind, exc_info=True)
            errors['runtime:' + kind] = type(exc).__name__
            rows = []
        by_id = {r['id']: r for r in rows}
        for item in parts[{'process': 'processes', 'subagent': 'subagents'}[kind]]:
            wid = item['id'].removeprefix(kind + ':')
            row = by_id.setdefault(wid, {'id': wid, 'title': wid, **{
                k: parts['identity'][k] for k in ('gateway', 'profile')}})
            # Terminal registry/transcript evidence outranks an earlier cached live probe.
            if item['state'] != 'running':
                row['runtime_state'] = item['state']
                row.pop('execution_observations', None)
        out[{'process': 'processes', 'subagent': 'subagents'}[kind]] = list(by_id.values())
    return out, errors


def settle_process_history(parts, panel, failures):
    """Project the settlement verdict without independently deciding successor success.

    assemble/_failures alone own historical failure retirement. Keep the exit's
    actual failed evidence in history, but do not leave handled work in Stuck.
    """
    retained = {f['id'] for f in failures}
    handled = {p['id'].removeprefix('process:') for p in parts['processes']
               if p['state'] == 'failed' and p['id'] not in retained}
    for row in panel['sections']['stuck'][:]:
        if row['kind'] == 'process' and row['id'] in handled:
            panel['sections']['stuck'].remove(row)
            row['detail'] = 'previous failed exit · handled by a successful later turn'
            panel['sections']['done'].append(row)


def settle_runtime(parts, panel):
    """Settlement and session metadata use the very same classified runtime rows."""
    result = dict(parts)
    for kind in ('process', 'subagent'):
        states = {r['id']: r.get('evidence_state') for rows in panel['sections'].values()
                  for r in rows if r['kind'] == kind}
        items = {i['id'].removeprefix(kind + ':'): dict(i) for i in parts[{'process': 'processes', 'subagent': 'subagents'}[kind]]}
        for wid, state in states.items():
            item = items.setdefault(wid, {'id': kind + ':' + wid, 'at': 0})
            item['state'] = state or 'unknown'
        result[{'process': 'processes', 'subagent': 'subagents'}[kind]] = list(items.values())
    return result
