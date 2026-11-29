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


# ---------------------------------------------------------------- result/marker identity

def test_valid_control_variants_are_accepted(fleet):
    a = historical_operator(fleet)
    _result_edit(a, lambda v: v.update(outcome='already_applied'))
    row = _event(a, RESULT)[0]  # the canonical publisher carries the same bytes
    a.remote['task_events', row['uid']]['payload'] = row['payload']
    assert _collect(a) is not None
    assert len(a.hub.calls) == 3


def test_unrelated_marker_and_result_events_do_not_become_ambiguous(fleet):
    a = historical_operator(fleet)
    _, marker = _event(a, MARKER)
    _, result = _event(a, RESULT)
    with kb.write_txn(a.f.h):
        for uid, kind, value in (('m2', MARKER, dict(marker, comment_id=marker['comment_id'] + 99)),
                                 ('r2', RESULT, dict(result, request_uid='another-request'))):
            a.f.h.execute('INSERT INTO task_events(uid,task_id,kind,payload,created_at,origin_gateway) VALUES (?,?,?,?,1,?)',
                          (uid, a.f.target, kind, json.dumps(value), 'hub'))
    assert _collect(a) is not None
    assert len(a.hub.calls) == 3  # the unrelated rows are never canonical-authenticated


def test_duplicate_result_for_same_request_is_ambiguous(fleet):
    a = historical_operator(fleet)
    row, _ = _event(a, RESULT)
    with kb.write_txn(a.f.h):
        a.f.h.execute('INSERT INTO task_events(uid,task_id,kind,payload,created_at,origin_gateway) VALUES (?,?,?,?,1,?)',
                      ('r-dup', a.f.target, RESULT, row['payload'], 'hub'))
    _refuses(a, 'result missing or ambiguous')


def test_marker_without_matching_result_request_is_refused(fleet):
    a = historical_operator(fleet)
    _edit(a, MARKER, lambda v: v.update(operator_request_uid='some-other-request'))
    _refuses(a, 'result missing or ambiguous')


@pytest.mark.parametrize('request_uid', ['', 7, None])
def test_marker_request_must_be_nonempty_string(fleet, request_uid):
    a = historical_operator(fleet)
    _edit(a, MARKER, lambda v: v.update(operator_request_uid=request_uid))
    _refuses(a, 'caller/request differs')


@pytest.mark.parametrize('caller', [None, 'worker-5', ['worker-5']])
def test_marker_caller_must_be_object(fleet, caller):
    a = historical_operator(fleet)
    _edit(a, MARKER, lambda v: v.update(operator_caller=caller))
    _refuses(a, 'caller/request differs')


@pytest.mark.parametrize('key', ['gateway', 'task_id', 'run_uid'])
@pytest.mark.parametrize('bad', ['', 5, None])
def test_each_caller_identity_atom_must_be_nonempty_string_when_all_copies_agree(fleet, key, bad):
    a = historical_operator(fleet)
    delivery_key = 'caller_' + key
    _edit(a, MARKER, lambda v: v['operator_caller'].update({key: bad}))
    _result_edit(a, lambda v: (v['caller'].update({key: bad}), v['operator_delivery'].update({delivery_key: bad})))
    _refuses(a, 'historical operator attribution differs')


def test_caller_origin_must_equal_local_comment_origin(fleet):
    a = historical_operator(fleet)
    with kb.write_txn(a.f.h):
        a.f.h.execute("UPDATE task_comments SET origin_gateway='worker-9' WHERE uid='comment-1'")
    _refuses(a, 'historical operator attribution differs')


@pytest.mark.parametrize('change', [lambda v: v.update(action='note'), lambda v: v.update(action=None),
                                    lambda v: v.update(outcome='failed'), lambda v: v.update(outcome=None)])
def test_result_action_and_outcome_are_exact(fleet, change):
    a = historical_operator(fleet)
    _result_edit(a, change)
    _refuses(a, 'historical operator attribution differs')


@pytest.mark.parametrize('key', ['request_uid', 'target_task_id', 'caller_gateway', 'caller_task_id',
                                 'caller_run_uid', 'executor_gateway'])
def test_each_remaining_result_delivery_identity_is_bound(fleet, key):
    a = historical_operator(fleet)
    _result_edit(a, lambda v: v['operator_delivery'].update({key: 'forged'}))
    _refuses(a, 'historical operator attribution differs|result missing')


@pytest.mark.parametrize('delivery', [None, 'text', [], {}])
def test_result_delivery_must_be_complete_object(fleet, delivery):
    a = historical_operator(fleet)
    _result_edit(a, lambda v: v.update(operator_delivery=delivery))
    _refuses(a, 'historical operator attribution differs')


def test_missing_delivery_identity_is_not_none_equal(fleet):
    a = historical_operator(fleet)
    _result_edit(a, lambda v: v['operator_delivery'].pop('content_sha256'))
    _refuses(a, 'historical operator attribution differs')


@pytest.mark.parametrize('kind,column,value', [(MARKER, 'origin_gateway', 'worker-5'), (RESULT, 'origin_gateway', 'worker-5'),
                                               (MARKER, 'run_id', 1), (RESULT, 'run_id', 1)])
def test_marker_and_result_event_rows_must_be_home_published_and_runless(fleet, kind, column, value):
    a = historical_operator(fleet)
    with kb.write_txn(a.f.h):
        a.f.h.execute('PRAGMA foreign_keys=OFF')
        a.f.h.execute(f'UPDATE task_events SET {column}=? WHERE task_id=? AND kind=?', (value, a.f.target, kind))
    _refuses(a, 'historical operator attribution differs')


# ---------------------------------------------------------------- local non-origin drift

@pytest.mark.parametrize('field', ['uid', 'author', 'body', 'created_at'])
def test_every_non_origin_local_field_must_equal_frozen(fleet, field):
    a = historical_operator(fleet)
    value = 99 if field == 'created_at' else 'drift'
    with kb.write_txn(a.f.h):
        a.f.h.execute(f"UPDATE task_comments SET {field}=? WHERE id=1", (value,))
    _refuses(a, 'differs beyond operator origin')


@pytest.mark.parametrize('field', ['uid', 'author', 'body', 'created_at'])
def test_frozen_side_non_origin_drift_is_also_refused(fleet, field):
    a = historical_operator(fleet)
    a.proof['consume']['seen_comments'][0][field] = 99 if field == 'created_at' else 'drift'
    _refuses(a, 'differs beyond operator origin')


def test_frozen_origin_must_be_exactly_home(fleet):
    a = historical_operator(fleet)
    a.proof['consume']['seen_comments'][0]['origin_gateway'] = 'worker-9'
    _refuses(a, 'differs beyond operator origin')


@pytest.mark.parametrize('side', ['local', 'frozen'])
def test_comment_count_must_match_complete_inventory(fleet, side):
    a = historical_operator(fleet)
    if side == 'local':
        _insert_comment(a, 'comment-2', frozen=False)
    else:
        a.proof['consume']['seen_comments'].append(copy.deepcopy(a.proof['consume']['seen_comments'][0]))
    _refuses(a, 'complete acknowledged comment inventory differs')


def test_only_origin_mismatched_comments_are_canonically_read_and_alignment_is_pairwise(fleet):
    a = historical_operator(fleet)
    _insert_comment(a, 'comment-2')
    assert _collect(a) is not None
    assert len(a.hub.calls) == 3  # equal sibling needs no operator provenance/canonical read
    with kb.write_txn(a.f.h):
        a.f.h.execute("UPDATE task_comments SET body='x' WHERE uid='comment-2'")
    a.hub.calls.clear()
    _refuses(a, 'differs beyond operator origin')


def test_collect_refuses_inside_any_transaction_before_observation(fleet):
    a = historical_operator(fleet)
    with kb.write_txn(a.f.h):
        with pytest.raises(ValueError, match='precede its writer'):
            _collect(a)
    assert not a.hub.calls


def test_staged_observation_is_exact_immutable_data(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    assert (staged.conn, staged.proof, staged.delivery, staged.used) == (a.f.h, cert.encode(a.proof), DELIVERY, False)
    assert staged.raw == comments._inventory(a.f.h, a.f.target)
    with pytest.raises(dataclasses.FrozenInstanceError):
        staged.delivery = 'other'


# ---------------------------------------------------------------- canonical envelope exactness

@pytest.mark.parametrize('change', [
    lambda r: None, lambda r: [r], lambda r: dict(r, board='other'), lambda r: dict(r, table='task_events'),
    lambda r: dict(r, uid='other'), lambda r: dict(r, state='tombstone'), lambda r: dict(r, state=None),
    lambda r: dict(r, row=None), lambda r: dict(r, row=[r['row']])])
def test_canonical_reply_envelope_is_exact(fleet, monkeypatch, change):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, change)
    with pytest.raises(ValueError, match='observation unavailable or mismatched'):
        _collect(a)


def test_envelope_check_applies_to_event_reads_not_only_comment_read(fleet, monkeypatch):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, lambda r: dict(r, state='tombstone'), table='task_events')
    with pytest.raises(ValueError, match='observation unavailable'):
        _collect(a)
    assert [t for t, _ in a.hub.calls] == ['task_comments', 'task_events']


@pytest.mark.parametrize('table', ['task_comments', 'task_events'])
@pytest.mark.parametrize('damage', ['extra', 'missing', 'deleted', 'uid', 'version0', 'versionbool', 'versionstr',
                                    'versiontoobig', 'seq0', 'seqbool', 'seqfloat'])
def test_canonical_row_shape_and_integers_are_exact(fleet, monkeypatch, table, damage):
    a = historical_operator(fleet)

    def mutate(reply):
        row = dict(reply['row'])
        {'extra': lambda: row.update(extra=1), 'missing': lambda: row.pop('hlc'), 'deleted': lambda: row.update(deleted_at=1),
         'uid': lambda: row.update(uid='other'), 'version0': lambda: row.update(version=0),
         'versionbool': lambda: row.update(version=True), 'versionstr': lambda: row.update(version='1'),
         'versiontoobig': lambda: row.update(version=2 ** 53), 'seq0': lambda: row.update(seq=0),
         'seqbool': lambda: row.update(seq=True), 'seqfloat': lambda: row.update(seq=1.0)}[damage]()
        return dict(reply, row=row)
    _remote_reply(a, monkeypatch, mutate, table)
    with pytest.raises(ValueError, match='canonical operator row is invalid'):
        _collect(a)


@pytest.mark.parametrize('table', ['task_comments', 'task_events'])
def test_canonical_integer_upper_boundary_is_accepted(fleet, monkeypatch, table):
    a = historical_operator(fleet)
    top = 2 ** 53 - 1
    if table == 'task_comments':  # the frozen comment is itself the canonical expectation
        a.proof['consume']['seen_comments'][0].update(version=top, seq=top)
    _remote_reply(a, monkeypatch, lambda r: dict(r, row=dict(r['row'], version=top, seq=top)), table)
    assert _collect(a) is not None


@pytest.mark.parametrize('field', ['body', 'author', 'created_at', 'origin_gateway', 'hlc', 'seq', 'version', 'updated_at'])
def test_canonical_comment_is_byte_exact_with_frozen_comment(fleet, monkeypatch, field):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, lambda r: dict(r, row=dict(r['row'], **{field: 'z' if field in ('body', 'author', 'hlc', 'origin_gateway') else 77})),
                  'task_comments')
    with pytest.raises(ValueError, match='differs from acknowledged source'):
        _collect(a)


@pytest.mark.parametrize('field', ['task_id', 'kind', 'payload', 'created_at', 'origin_gateway'])
def test_canonical_event_fields_must_equal_local_event(fleet, monkeypatch, field):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, lambda r: dict(r, row=dict(r['row'], **{field: 99 if field == 'created_at' else 'z'})), 'task_events')
    with pytest.raises(ValueError, match='differs from acknowledged source'):
        _collect(a)


def test_canonical_event_bookkeeping_that_is_not_provenance_may_differ(fleet, monkeypatch):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, lambda r: dict(r, row=dict(r['row'], ord=7, seq=8, hlc='other-hlc', updated_at=9)), 'task_events')
    assert _collect(a) is not None


def test_canonical_event_run_uid_must_be_null(fleet, monkeypatch):
    a = historical_operator(fleet)
    _remote_reply(a, monkeypatch, lambda r: dict(r, row=dict(r['row'], run_uid='run')), 'task_events')
    with pytest.raises(ValueError, match='differs from acknowledged source'):
        _collect(a)


@pytest.mark.parametrize('kind', [MARKER, RESULT])
def test_each_marker_and_result_event_is_independently_read(fleet, monkeypatch, kind):
    a = historical_operator(fleet)
    uid = _event(a, kind)[0]['uid']
    _remote_reply_uid(a, monkeypatch, uid)
    with pytest.raises(ValueError, match='differs from acknowledged source'):
        _collect(a)
    assert ('task_events', uid) in a.hub.calls


def _remote_reply_uid(a, monkeypatch, target):
    original = a.hub.row_evidence

    def row_evidence(board, table, uid, **kwargs):
        reply = original(board, table, uid, **kwargs)
        return dict(reply, row=dict(reply['row'], payload='{}')) if uid == target else reply
    monkeypatch.setattr(a.hub, 'row_evidence', row_evidence)


# ---------------------------------------------------------------- bind clauses

def test_bind_none_is_the_only_pass_through(fleet):
    a = historical_operator(fleet)
    with app._writer(a.f.h):
        assert comments.bind(a.f.h, a.proof, DELIVERY, None) is None
        for bad in (object(), False, '', 0):
            with pytest.raises(ValueError, match='already consumed or invalid'):
                comments.bind(a.f.h, a.proof, DELIVERY, bad)


def test_bind_requires_unused_observation_and_each_writer_atom_independently(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        with pytest.raises(ValueError, match='already consumed or invalid'):
            comments.bind(a.f.h, a.proof, DELIVERY, dataclasses.replace(staged, used=True))
        assert not staged.used  # the replacement, not original, was refused
    for kwargs in (dict(permit=False), dict(invocation=False), dict(txn=False)):
        staged = _collect(a)
        with _context(a.f.h, **kwargs):
            with pytest.raises(ValueError, match='not bound to exact writer'):
                comments.bind(a.f.h, a.proof, DELIVERY, staged)
        assert staged.used, kwargs
    # adjacent valid: all three atoms present with no other difference
    staged = _collect(a)
    with _context(a.f.h):
        assert comments.bind(a.f.h, a.proof, DELIVERY, staged).raw == staged.raw


@pytest.mark.parametrize('field', ['conn', 'proof', 'delivery'])
def test_bind_observation_identity_atoms_are_each_checked(fleet, field):
    a = historical_operator(fleet)
    staged = _collect(a)
    value = {'conn': a.f.w, 'proof': 'not-the-proof', 'delivery': 'other-delivery'}[field]
    with app._writer(a.f.h):
        with pytest.raises(ValueError, match='not bound to exact writer'):
            comments.bind(a.f.h, a.proof, DELIVERY, dataclasses.replace(staged, **{field: value}))


def test_bound_captures_the_writer_invocation_and_staged_snapshot(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        assert bound.invocation is app._INVOCATION.get()
        assert (bound.conn, bound.proof, bound.delivery, bound.raw, bound.used) == (a.f.h, staged.proof, DELIVERY, staged.raw, False)


# ---------------------------------------------------------------- seen clauses and failure consumption

def test_seen_returns_maximum_frozen_comment_id_and_marks_bound_used(fleet):
    a = historical_operator(fleet)
    _insert_comment(a, 'comment-2')
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        expected = a.f.h.execute('SELECT max(id) FROM task_comments WHERE task_id=?', (a.f.target,)).fetchone()[0]
        assert expected == 2
        assert comments.seen(a.f.h, a.proof, DELIVERY, bound) == expected
        assert bound.used


def test_seen_rejects_non_bound_values(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        for bad in (None, staged, object()):
            with pytest.raises(ValueError, match='already consumed or invalid'):
                comments.seen(a.f.h, a.proof, DELIVERY, bad)
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        with pytest.raises(ValueError, match='already consumed or invalid'):
            comments.seen(a.f.h, a.proof, DELIVERY, dataclasses.replace(bound, used=True))
        assert not bound.used


@pytest.mark.parametrize('field', ['conn', 'delivery', 'proof', 'invocation'])
def test_seen_each_bound_identity_atom_is_checked_and_failure_consumes(fleet, field):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        other = {'conn': a.f.w, 'delivery': 'other', 'proof': 'p', 'invocation': object()}[field]
        replaced = dataclasses.replace(bound, **{field: other})
        with pytest.raises(ValueError, match='changed or escaped'):
            comments.seen(a.f.h, a.proof, DELIVERY, replaced)
        assert replaced.used
        assert comments.seen(a.f.h, a.proof, DELIVERY, bound) == 1  # adjacent valid original


def test_seen_failure_consumes_bound_and_never_revives(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        with pytest.raises(ValueError, match='changed or escaped'):
            comments.seen(a.f.h, dict(a.proof, intent=dict(a.proof['intent'], board='x')), DELIVERY, bound)
        assert bound.used
        with pytest.raises(ValueError, match='already consumed'):
            comments.seen(a.f.h, a.proof, DELIVERY, bound)


@pytest.mark.parametrize('kwargs', [dict(permit=False), dict(invocation=False), dict(txn=False)])
def test_seen_each_live_writer_atom_is_checked(fleet, kwargs):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
    # Re-create the same invocation identity while removing one writer atom at a time.
    with contextlib.ExitStack() as stack:
        if kwargs.get('txn', True):
            stack.enter_context(kb.write_txn(a.f.h))
        if kwargs.get('permit', True):
            stack.callback(app._PERMIT.reset, app._PERMIT.set(a.f.h))
        if kwargs.get('invocation', True):
            stack.callback(app._INVOCATION.reset, app._INVOCATION.set(bound.invocation))
        with pytest.raises(ValueError, match='changed or escaped'):
            comments.seen(a.f.h, a.proof, DELIVERY, bound)
        assert bound.used


def test_seen_valid_with_reconstructed_invocation_control(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
    with kb.write_txn(a.f.h), contextlib.ExitStack() as stack:
        stack.callback(app._PERMIT.reset, app._PERMIT.set(a.f.h))
        stack.callback(app._INVOCATION.reset, app._INVOCATION.set(bound.invocation))
        assert comments.seen(a.f.h, a.proof, DELIVERY, bound) == 1


@pytest.mark.parametrize('change', ['event_payload', 'event_added', 'comment_added_other_task_ok'])
def test_seen_snapshot_includes_operator_events_but_not_other_tasks(fleet, change):
    a = historical_operator(fleet)
    staged = _collect(a)
    with kb.write_txn(a.f.h):
        if change == 'event_payload':
            a.f.h.execute("UPDATE task_events SET payload=payload||' ' WHERE kind=? AND task_id=?", (RESULT, a.f.target))
        elif change == 'event_added':
            a.f.h.execute('INSERT INTO task_events(uid,task_id,kind,payload,created_at,origin_gateway) VALUES (?,?,?,?,1,?)',
                          ('late', a.f.target, RESULT, '{}', 'hub'))
        else:
            a.f.h.execute('INSERT INTO task_comments(uid,task_id,author,body,created_at,origin_gateway) '
                          "VALUES ('foreign','another-task','a','b',1,'hub')")
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        if change == 'comment_added_other_task_ok':
            assert comments.seen(a.f.h, a.proof, DELIVERY, bound) == 1
        else:
            with pytest.raises(ValueError, match='changed or escaped'):
                comments.seen(a.f.h, a.proof, DELIVERY, bound)


def test_unrelated_event_kind_does_not_perturb_snapshot(fleet):
    a = historical_operator(fleet)
    staged = _collect(a)
    _insert_events(a, 3, 'unrelated_kind')
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, DELIVERY, staged)
        assert comments.seen(a.f.h, a.proof, DELIVERY, bound) == 1


# ---------------------------------------------------------------- resource limits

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


def test_source_byte_bound_is_exact_utf8_aggregate_across_both_tables(fleet, monkeypatch):
    a = historical_operator(fleet)
    with kb.write_txn(a.f.h):  # multibyte: byte count is 4x character count
        a.f.h.execute("UPDATE task_comments SET body=? WHERE uid='comment-1'", ('😀' * 100,))
    a.proof['consume']['seen_comments'][0]['body'] = '😀' * 100
    total = _source_total(a)
    assert _source_total(a, with_events=False) < total - 100  # both tables contribute
    monkeypatch.setattr(comments, 'MAX_BYTES', total)
    comments._inventory(a.f.h, a.f.target)
    monkeypatch.setattr(comments, 'MAX_BYTES', total - 1)
    with pytest.raises(ValueError, match='source bounds'):
        comments._inventory(a.f.h, a.f.target)
    # comment-only phase is bounded independently of absent event bytes
    monkeypatch.setattr(comments, 'MAX_BYTES', _source_total(a, with_events=False))
    comments._inventory(a.f.h, a.f.target, with_events=False)
    monkeypatch.setattr(comments, 'MAX_BYTES', _source_total(a, with_events=False) - 1)
    with pytest.raises(ValueError, match='source bounds'):
        comments._inventory(a.f.h, a.f.target, with_events=False)


def test_second_table_alone_can_exceed_aggregate_bound(fleet, monkeypatch):
    a = historical_operator(fleet)
    comments_only, total = _source_total(a, with_events=False), _source_total(a)
    assert total > comments_only
    monkeypatch.setattr(comments, 'MAX_BYTES', total - 1)
    assert comments._inventory(a.f.h, a.f.target, with_events=False)
    with pytest.raises(ValueError, match='source bounds'):
        comments._inventory(a.f.h, a.f.target)


@pytest.mark.parametrize('table,kind,limit', [('comments', None, 512), ('events', RESULT, 1024), ('events', 'ignored', 1024)])
def test_row_count_limits_are_inclusive_scoped_and_kind_filtered(fleet, table, kind, limit):
    a = historical_operator(fleet)
    existing = a.f.h.execute('SELECT count(*) FROM task_%s WHERE task_id=?' % ('comments' if table == 'comments' else 'events'),
                             (a.f.target,)).fetchone()[0]
    if table == 'comments':
        with kb.write_txn(a.f.h):
            a.f.h.executemany('INSERT INTO task_comments(uid,task_id,author,body,created_at,origin_gateway) VALUES (?,?,?,?,1,?)',
                              [(f'c{i}', a.f.target, 'a', 'b', 'hub') for i in range(limit - existing)])
        # a foreign task's rows never count
        with kb.write_txn(a.f.h):
            a.f.h.execute("INSERT INTO task_comments(uid,task_id,author,body,created_at,origin_gateway) VALUES ('f','foreign','a','b',1,'hub')")
        assert comments._inventory(a.f.h, a.f.target, with_events=False)
        _insert_comment(a, 'one-too-many', frozen=False)
        with pytest.raises(ValueError, match='source bounds'):
            comments._inventory(a.f.h, a.f.target, with_events=False)
        return
    base = a.f.h.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind IN (?,?)', (a.f.target, MARKER, RESULT)).fetchone()[0]
    _insert_events(a, (limit - base if kind == RESULT else limit + 50), kind)
    _insert_events(a, 5, RESULT, task='foreign')
    assert comments._inventory(a.f.h, a.f.target)
    if kind == RESULT:
        _insert_events(a, 1, MARKER)
        with pytest.raises(ValueError, match='source bounds'):
            comments._inventory(a.f.h, a.f.target)


def test_derived_json_bound_is_independent_of_sql_byte_bound(fleet):
    a = historical_operator(fleet)
    base = len(comments._inventory(a.f.h, a.f.target, with_events=False))

    def set_body(text):
        with kb.write_txn(a.f.h):
            a.f.h.execute("UPDATE task_comments SET body=? WHERE uid='comment-1'", (text,))
    emoji = 100000  # 4 SQL bytes but 12 JSON bytes each
    pad = cert.MAX_BYTES - base - emoji * 12 + len('Exact historical instruction')
    set_body('😀' * emoji + 'x' * pad)
    assert len(comments._inventory(a.f.h, a.f.target, with_events=False)) == cert.MAX_BYTES
    assert _source_total(a, with_events=False) <= comments.MAX_BYTES  # SQL bounds pass; only derived JSON can refuse
    set_body('😀' * emoji + 'x' * (pad + 1))
    with pytest.raises(ValueError, match='oversized'):
        comments._inventory(a.f.h, a.f.target, with_events=False)


def test_deleted_comment_column_is_a_hard_refusal_but_scoped_to_task(fleet):
    a = historical_operator(fleet)
    with kb.write_txn(a.f.h):
        a.f.h.execute('ALTER TABLE task_comments ADD COLUMN deleted_at INTEGER')
        a.f.h.execute("INSERT INTO task_comments(uid,task_id,author,body,created_at,origin_gateway,deleted_at) "
                      "VALUES ('f','foreign','a','b',1,'hub',1)")
    assert comments._inventory(a.f.h, a.f.target)
    with kb.write_txn(a.f.h):
        a.f.h.execute("UPDATE task_comments SET deleted_at=1 WHERE uid='comment-1'")
    with pytest.raises(ValueError, match='was deleted'):
        comments._inventory(a.f.h, a.f.target)
    with pytest.raises(ValueError, match='was deleted'):
        comments._inventory(a.f.h, a.f.target, with_events=False)
