"""Clause-isolating guards for historical operator comment provenance.

Each case changes ONE atom of an otherwise valid actual-producer fixture
(core operator producer + synthetic Board adapter, no server or network).
The valid control is asserted first in every group, so a refusal can only come
from the single changed atom.  Unit/control proof only, NOT composed HTTP proof.
"""


import contextlib


import copy


import dataclasses


import json


import pytest


from hermes_cli import kanban_release_application as app


from hermes_cli import kanban_release_certificate as cert


from hermes_cli import kanban_release_comment_provenance as comments


from tests.hermes_cli import test_kanban_operator_call as operator_helpers


from tests.hermes_cli.test_owner_release_comment_provenance import historical_operator


fleet = operator_helpers.fleet


kb = operator_helpers.kb


MARKER, RESULT = 'operator_call_commented', 'operator_call_result'


DELIVERY = 'delivery-1'


def _collect(a):
    return comments.collect(a.f.h, a.hub, a.proof, DELIVERY)


def _refuses(a, match=None):
    with pytest.raises(ValueError, match=match):
        _collect(a)
    assert not a.hub.calls  # local/provenance refusal precedes every canonical read


def _event(a, kind):
    row = dict(a.f.h.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?', (a.f.target, kind)).fetchone())
    return row, json.loads(row['payload'])


def _edit(a, kind, change):
    row, value = _event(a, kind)
    change(value)
    with kb.write_txn(a.f.h):
        a.f.h.execute('UPDATE task_events SET payload=? WHERE uid=?', (json.dumps(value), row['uid']))


def _result_edit(a, change):
    _edit(a, RESULT, change)


def _insert_comment(a, uid, task=None, *, frozen=True):
    task = task or a.f.target
    row = dict(uid=uid, task_id=task, author='other/author', body='body ' + uid, created_at=5, origin_gateway='hub')
    with kb.write_txn(a.f.h):
        a.f.h.execute('INSERT INTO task_comments(uid,task_id,author,body,created_at,origin_gateway) VALUES (?,?,?,?,?,?)',
                      tuple(row.values()))
    if frozen and task == a.f.target:
        a.proof['consume']['seen_comments'].append(dict(row, seq=1, version=1, hlc='h', updated_at=1, deleted_at=None))
    return row


def _insert_events(a, count, kind, task=None):
    with kb.write_txn(a.f.h):
        a.f.h.executemany('INSERT INTO task_events(uid,task_id,kind,payload,created_at,origin_gateway) VALUES (?,?,?,?,1,?)',
                          [(f'{kind}-{task}-{i}', task or a.f.target, kind, '{}', 'hub') for i in range(count)])


def _remote_reply(a, monkeypatch, change, table=None):
    original = a.hub.row_evidence

    def row_evidence(board, got_table, uid, **kwargs):
        reply = original(board, got_table, uid, **kwargs)
        if table in (None, got_table):
            reply = change(reply)
        return reply
    monkeypatch.setattr(a.hub, 'row_evidence', row_evidence)


@contextlib.contextmanager
def _context(conn, *, permit=True, invocation=True, txn=True):
    """Selectively reproduce the writer atoms to isolate each bind/seen clause."""
    tokens = []
    with contextlib.ExitStack() as stack:
        if txn:
            stack.enter_context(kb.write_txn(conn))
        if permit:
            tokens.append((app._PERMIT, app._PERMIT.set(conn)))
        if invocation:
            tokens.append((app._INVOCATION, app._INVOCATION.set(object())))
        try:
            yield
        finally:
            for var, token in reversed(tokens):
                var.reset(token)


def _staged_bound(a):
    staged = _collect(a)
    bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
    return staged, bound


def _remote_reply_uid(a, monkeypatch, target):
    original = a.hub.row_evidence

    def row_evidence(board, table, uid, **kwargs):
        reply = original(board, table, uid, **kwargs)
        return dict(reply, row=dict(reply['row'], payload='{}')) if uid == target else reply
    monkeypatch.setattr(a.hub, 'row_evidence', row_evidence)


def _utf8_size(value):
    return 0 if value is None else len(str(value).encode('utf-8'))


def _source_total(a, with_events=True):
    total = 0
    for table, fields, where, args in (
            ('task_comments', comments._COMMENT, 'task_id=?', (a.f.target,)),
            ('task_events', comments._EVENT, 'task_id=? AND kind IN (?,?)', (a.f.target, *comments._KINDS))):
        if table == 'task_events' and not with_events:
            continue
        for row in a.f.h.execute(f'SELECT {",".join(fields)} FROM {table} WHERE {where}', args):
            total += sum(_utf8_size(v) for v in row)
    return total
