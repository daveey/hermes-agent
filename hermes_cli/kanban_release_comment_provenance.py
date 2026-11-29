"""Historical operator attribution for one private HOME application invocation.

Canonical publisher identity and local operator-caller attribution are distinct.
This observation explains that difference; it never supplies release authority.
Current canonical complete-comment and all private application gates still apply.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from hermes_cli import kanban_release_application as app, kanban_release_certificate as cert

MAX_ROWS = 512
MAX_BYTES = cert.MAX_BYTES
_COMMENT = ('id', 'uid', 'task_id', 'author', 'body', 'created_at', 'origin_gateway')
_EVENT = ('uid', 'task_id', 'kind', 'payload', 'created_at', 'origin_gateway', 'run_id')
_LOGICAL = _COMMENT[1:]
_KINDS = ('operator_call_commented', 'operator_call_result')


def _inventory(conn, tid, *, with_events=True):
    # Keep aggregate bounds and body transfer on one SQLite snapshot. Without a
    # read reservation, a concurrent append/edit can exceed the checked bounds
    # between the aggregate SELECT and the field SELECT. No network holds it.
    own = not conn.in_transaction
    if own:
        conn.execute('BEGIN')
    try:
        return _snapshot(conn, tid, with_events=with_events)
    finally:
        if own:
            conn.rollback()


def _snapshot(conn, tid, *, with_events):
    specs = [('task_comments', _COMMENT, 'task_id=?', (tid,), MAX_ROWS),
             ('task_events', _EVENT, 'task_id=? AND kind IN (?,?)', (tid, *_KINDS), 2 * MAX_ROWS)]
    if not with_events:
        specs = specs[:1]
    total = 0
    # Aggregate source-byte bounds precede BOTH transfers, including multibyte
    # strings. LIMIT after fetchall would not bound the actual input transfer.
    for table, fields, where, args, count in specs:
        size = '+'.join(f'coalesce(length(CAST({key} AS BLOB)),0)' for key in fields)
        row = conn.execute(f'SELECT count(*),coalesce(sum({size}),0),coalesce(max({size}),0) '
                           f'FROM {table} WHERE {where}', args).fetchone()
        total += row[1]
        if row[0] > count or row[2] > MAX_BYTES or total > MAX_BYTES:
            raise ValueError('HOME operator comment source bounds exceeded')
    if 'deleted_at' in {r[1] for r in conn.execute('PRAGMA table_info(task_comments)')}:
        if conn.execute('SELECT 1 FROM task_comments WHERE task_id=? AND deleted_at IS NOT NULL LIMIT 1', (tid,)).fetchone():
            raise ValueError('HOME acknowledged comment was deleted')
    rows = [[dict(row) for row in conn.execute(f'SELECT {",".join(fields)} FROM {table} WHERE {where} ORDER BY uid', args)]
            for table, fields, where, args, _ in specs]
    raw = cert.encode(dict(comments=rows[0], events=rows[1] if with_events else []))
    cert.parse(raw)  # Independently bound derived JSON, not merely SQL BLOBs.
    return raw


def _operator(comment, events, home, board):
    marks = [(e, cert.parse(e['payload'])) for e in events if e['kind'] == _KINDS[0]]
    marks = [(e, p) for e, p in marks if isinstance(p, dict) and p.get('comment_id') == comment['id']]
    if len(marks) != 1:
        raise ValueError('HOME operator comment marker missing or ambiguous')
    marker, payload = marks[0]
    caller, request = payload.get('operator_caller'), payload.get('operator_request_uid')
    if (not isinstance(caller, dict) or not isinstance(request, str) or not request
            or type(payload.get('comment_id')) is not int):
        raise ValueError('HOME operator comment caller/request differs')
    results = [(e, cert.parse(e['payload'])) for e in events if e['kind'] == _KINDS[1]]
    results = [(e, p) for e, p in results if isinstance(p, dict) and p.get('request_uid') == request]
    if len(results) != 1:
        raise ValueError('HOME operator comment result missing or ambiguous')
    result, value = results[0]
    delivery = value.get('operator_delivery')
    expected = dict(request_uid=request, target_task_id=comment['task_id'], board=board,
                    caller_gateway=caller.get('gateway'), caller_task_id=caller.get('task_id'),
                    caller_run_uid=caller.get('run_uid'), executor_gateway=home, comment_id=comment['id'],
                    content_sha256=hashlib.sha256(comment['body'].encode('utf-8')).hexdigest())
    if (any(not isinstance(caller.get(k), str) or not caller[k] for k in ('gateway', 'task_id', 'run_uid'))
            or caller['gateway'] != comment['origin_gateway'] or caller['gateway'] == home
            or comment['author'] != caller['gateway'] + '/' + caller['task_id']
            or cert.encode(dict(caller=value.get('caller'))) != cert.encode(dict(caller=caller))
            or value.get('executor_gateway') != home
            or value.get('action') != 'comment' or value.get('outcome') not in ('applied', 'already_applied')
            or not isinstance(delivery, dict)
            or any(cert.encode(dict(value=delivery.get(k))) != cert.encode(dict(value=v)) for k, v in expected.items())
            or any(e['task_id'] != comment['task_id'] or e['origin_gateway'] != home or e['run_id'] is not None
                   for e in (marker, result))):
        raise ValueError('HOME historical operator attribution differs')
    return marker, result


def _canonical(hub, board, table, uid, expected):
    reply = hub.row_evidence(board, table, uid, max_response_bytes=MAX_BYTES)
    if (not isinstance(reply, dict) or reply.get('board') != board or reply.get('table') != table
            or reply.get('uid') != uid or reply.get('state') != 'live' or not isinstance(reply.get('row'), dict)):
        raise ValueError('HOME canonical operator observation unavailable or mismatched')
    row = reply['row']
    fields = cert._COMMENT if table == 'task_comments' else cert._EVENT
    if (not cert._exact(row, fields) or row['deleted_at'] is not None or row['uid'] != uid
            or not all(cert._integer(row[k], 1) for k in ('version', 'seq'))):
        raise ValueError('HOME canonical operator row is invalid')
    cert.parse(cert.encode(row))
    if table == 'task_comments':
        matched = cert.encode(row) == cert.encode(expected)
    else:
        matched = (row['run_uid'] is None and all(cert.encode(dict(value=row[k])) == cert.encode(dict(value=expected[k]))
                   for k in _EVENT if k != 'run_id'))
    if not matched:
        raise ValueError('HOME canonical operator row differs from acknowledged source')


@dataclass(frozen=True, slots=True)
class _Observation:
    conn: object
    proof: str
    delivery: str
    raw: str
    used: bool = False


@dataclass(frozen=True, slots=True)
class _Bound:
    conn: object
    proof: str
    delivery: str
    raw: str
    invocation: object
    used: bool = False


def collect(conn, hub, proof, delivery):
    """Stage bounded historical DATA outside any writer; no application effects."""
    if conn.in_transaction:
        raise ValueError('HOME comment observation must precede its writer')
    body, home = proof['intent'], proof['renewal']['origin_gateway']
    local = cert.parse(_inventory(conn, body['task_id'], with_events=False))['comments']
    expected = proof['consume']['seen_comments']
    if (len(local) == len(expected) and cert.encode(dict(rows=[{k: r[k] for k in _LOGICAL} for r in local]))
            == cert.encode(dict(rows=[{k: r[k] for k in _LOGICAL} for r in expected]))):
        return None  # No historical-operator/network prerequisite for strict equality.
    raw = _inventory(conn, body['task_id'])
    snapshot = cert.parse(raw)
    comments, events = snapshot['comments'], snapshot['events']
    expected = proof['consume']['seen_comments']
    if len(comments) != len(expected):
        raise ValueError('HOME complete acknowledged comment inventory differs')
    mismatches = []
    for local, frozen in zip(comments, expected):
        if cert.encode({k: local[k] for k in _LOGICAL}) == cert.encode({k: frozen[k] for k in _LOGICAL}):
            continue
        if (frozen['origin_gateway'] != home or cert.encode({k: local[k] for k in _LOGICAL if k != 'origin_gateway'})
                != cert.encode({k: frozen[k] for k in _LOGICAL if k != 'origin_gateway'})):
            raise ValueError('HOME acknowledged comment differs beyond operator origin')
        marker, result = _operator(local, events, home, body['board'])
        mismatches.append((local, frozen, marker, result))
    if not mismatches:
        return None  # Strict legacy path: no new authority or network prerequisite.
    for local, frozen, marker, result in mismatches:
        _canonical(hub, body['board'], 'task_comments', local['uid'], frozen)
        for event in (marker, result):
            _canonical(hub, body['board'], 'task_events', event['uid'], event)
    return _Observation(conn, cert.encode(proof), delivery, raw)


def bind(conn, proof, delivery, observation):
    """Consume staging once INSIDE the actual unique private application writer."""
    if observation is None:
        return None
    if type(observation) is not _Observation or observation.used:
        raise ValueError('HOME operator observation already consumed or invalid')
    object.__setattr__(observation, 'used', True)  # Failed assembly cannot revive staging.
    if (app._PERMIT.get() is not conn or app._INVOCATION.get() is None or not conn.in_transaction
            or observation.conn is not conn or observation.proof != cert.encode(proof) or observation.delivery != delivery):
        raise ValueError('HOME operator observation is not bound to exact writer/proof/delivery')
    return _Bound(conn, observation.proof, delivery, observation.raw, app._INVOCATION.get())


def seen(conn, proof, delivery, bound):
    """SQL-only snapshot revalidation; private intent validation remains separate."""
    if type(bound) is not _Bound or bound.used:
        raise ValueError('HOME bound operator observation already consumed or invalid')
    object.__setattr__(bound, 'used', True)
    if (bound.conn is not conn or bound.delivery != delivery
            or bound.proof != cert.encode(proof) or bound.invocation is not app._INVOCATION.get()
            or app._PERMIT.get() is not conn or not conn.in_transaction
            or _inventory(conn, proof['intent']['task_id']) != bound.raw):
        raise ValueError('HOME operator comment/provenance observation changed or escaped its writer')
    comments = cert.parse(bound.raw)['comments']
    return max((row['id'] for row in comments), default=None)
