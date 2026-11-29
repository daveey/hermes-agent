"""Historical operator provenance eligibility, NOT composed HTTP/application proof."""
import copy
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_release_assemble as assemble
from hermes_cli import kanban_release_comment_provenance as comments
from hermes_cli import kanban_release_application as app
from tests.hermes_cli import test_kanban_operator_call as operator_helpers

fleet = operator_helpers.fleet


def historical_operator(fleet, text='Exact historical instruction'):
    f = fleet
    with operator_helpers.kb.write_txn(f.h):
        f.h.execute('ALTER TABLE task_comments ADD COLUMN uid TEXT')
    out = operator_helpers._submit(f, dict(op='operator', action='comment', task_id=f.target, text=text))
    assert out['status'] == 'pending'
    operator_helpers._round(f)
    comment = dict(f.h.execute('SELECT * FROM task_comments WHERE task_id=?', (f.target,)).fetchone())
    # The synthetic operator adapter does not synchronize comment UIDs. Assign
    # this disposable identity as the actual Board producer does, not its origin.
    with operator_helpers.kb.write_txn(f.h):
        f.h.execute("UPDATE task_comments SET uid='comment-1' WHERE id=?", (comment['id'],))
        f.h.execute("UPDATE task_events SET origin_gateway='hub' WHERE task_id=? AND kind IN "
                    "('operator_call_commented','operator_call_result')", (f.target,))
    comment['uid'] = 'comment-1'
    assert comment['origin_gateway'] == 'worker-5'
    canonical = {k: comment[k] for k in ('uid', 'task_id', 'author', 'body', 'created_at', 'origin_gateway')}
    canonical.update(origin_gateway='hub', seq=100, version=1, hlc='1000000000000-0000-server', updated_at=100, deleted_at=None)
    proof = dict(intent=dict(task_id=f.target, board='default'), renewal=dict(origin_gateway='hub'),
                 consume=dict(seen_comments=[canonical]))
    remote = {('task_comments', 'comment-1'): canonical}
    for row in f.h.execute("SELECT * FROM task_events WHERE task_id=? AND kind IN ('operator_call_commented','operator_call_result')", (f.target,)):
        value = {k: row[k] for k in ('uid', 'task_id', 'kind', 'payload', 'created_at', 'origin_gateway')}
        value.update(origin_gateway='hub', run_uid=None, ord=100, seq=100, version=1,
                     hlc='1000000000000-0000-server', updated_at=100, deleted_at=None)
        remote['task_events', row['uid']] = value
    class Hub:
        def __init__(self):
            self.calls = []
        def row_evidence(self, board, table, uid, **kwargs):
            assert not f.h.in_transaction
            assert board == 'default'
            self.calls.append((table, uid))
            return dict(board=board, table=table, uid=uid, state='live', row=copy.deepcopy(remote[table, uid]))
    return SimpleNamespace(f=f, proof=proof, remote=remote, hub=Hub())


def test_actual_operator_comment_origin_is_preserved_while_canonical_snapshot_is_authenticated(fleet):
    a = historical_operator(fleet)
    with pytest.raises(ValueError, match='complete acknowledged inventory'):
        assemble._comments(a.f.h, a.proof)
    observed = comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    assert observed is not None
    assert len(a.hub.calls) == 3
    assert a.f.h.execute("SELECT origin_gateway FROM task_comments WHERE uid='comment-1'").fetchone()[0] == 'worker-5'
    assert a.proof['consume']['seen_comments'][0]['origin_gateway'] == 'hub'


@pytest.mark.parametrize('damage', ['missing_marker', 'missing_result', 'duplicate_marker', 'bad_digest',
                                   'caller', 'author', 'board', 'comment_id', 'marker_bool', 'executor'])
def test_historical_operator_eligibility_is_positive_not_content_only(fleet, damage):
    a = historical_operator(fleet)
    with operator_helpers.kb.write_txn(a.f.h):
        if damage.startswith('missing_'):
            kind = 'operator_call_commented' if damage == 'missing_marker' else 'operator_call_result'
            a.f.h.execute('DELETE FROM task_events WHERE task_id=? AND kind=?', (a.f.target, kind))
        elif damage == 'author':
            a.f.h.execute("UPDATE task_comments SET author='forged' WHERE uid='comment-1'")
            a.proof['consume']['seen_comments'][0]['author'] = 'forged'
        else:
            kind = 'operator_call_commented' if damage in ('duplicate_marker', 'marker_bool') else 'operator_call_result'
            row = dict(a.f.h.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?', (a.f.target, kind)).fetchone())
            value = json.loads(row['payload'])
            if damage == 'duplicate_marker':
                a.f.h.execute('INSERT INTO task_events(uid,task_id,kind,payload,created_at,origin_gateway) '
                              "VALUES ('duplicate',?,?,?,1,'hub')", (a.f.target, kind, row['payload']))
            else:
                if damage == 'marker_bool':
                    value['comment_id'] = True
                elif damage == 'caller':
                    value['caller']['run_uid'] = 'another'
                elif damage == 'executor':
                    value['executor_gateway'] = 'foreign'
                else:
                    key, changed = {'bad_digest': ('content_sha256', '0' * 64), 'board': ('board', 'other'),
                                    'comment_id': ('comment_id', True)}[damage]
                    value['operator_delivery'][key] = changed
                a.f.h.execute('UPDATE task_events SET payload=? WHERE uid=?', (json.dumps(value), row['uid']))
    with pytest.raises(ValueError):
        comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    assert not a.hub.calls


@pytest.mark.parametrize('table,field,value', [('task_comments', 'body', 'edited'), ('task_comments', 'deleted_at', 1),
                                             ('task_events', 'payload', '{}'), ('task_events', 'run_uid', 'another')])
def test_authenticated_canonical_observations_must_match_exact_source(fleet, table, field, value):
    a = historical_operator(fleet)
    key = next(key for key in a.remote if key[0] == table)
    a.remote[key][field] = value
    with pytest.raises(ValueError):
        comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')


def test_unique_writer_binding_and_consumption_are_not_ambient(fleet):
    a = historical_operator(fleet)
    staged = comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, 'delivery-1', staged)
        assert comments.seen(a.f.h, a.proof, 'delivery-1', bound) == 1
        with pytest.raises(ValueError, match='already consumed'):
            comments.seen(a.f.h, a.proof, 'delivery-1', bound)
        with pytest.raises(ValueError, match='already consumed'):
            comments.bind(a.f.h, a.proof, 'delivery-1', staged)
    with app._writer(a.f.h):
        with pytest.raises(ValueError):
            comments.seen(a.f.h, a.proof, 'delivery-1', bound)
        with pytest.raises(ValueError):
            comments.bind(a.f.h, a.proof, 'delivery-1', staged)


@pytest.mark.parametrize('damage', ['origin', 'body', 'new_comment', 'marker', 'deleted'])
def test_local_drift_after_external_observation_refuses_inside_real_writer(fleet, damage):
    a = historical_operator(fleet)
    staged = comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    with operator_helpers.kb.write_txn(a.f.h):
        if damage == 'new_comment':
            operator_helpers.kb.add_comment(a.f.h, a.f.target, 'other', 'new instruction', system=True)
        elif damage == 'deleted':
            a.f.h.execute("DELETE FROM task_comments WHERE uid='comment-1'")
        elif damage == 'marker':
            a.f.h.execute("UPDATE task_events SET payload='{}' WHERE task_id=? AND kind='operator_call_commented'", (a.f.target,))
        else:
            column = 'origin_gateway' if damage == 'origin' else 'body'
            a.f.h.execute(f"UPDATE task_comments SET {column}='changed' WHERE uid='comment-1'")
    with app._writer(a.f.h):
        bound = comments.bind(a.f.h, a.proof, 'delivery-1', staged)
        with pytest.raises(ValueError, match='changed or escaped'):
            comments.seen(a.f.h, a.proof, 'delivery-1', bound)


@pytest.mark.parametrize('damage', ['outside', 'conn', 'proof', 'delivery', 'next_invocation'])
def test_observation_cannot_be_rebound_or_used_by_other_identity(fleet, damage):
    a = historical_operator(fleet)
    staged = comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    if damage == 'outside':
        with pytest.raises(ValueError):
            comments.bind(a.f.h, a.proof, 'delivery-1', staged)
        assert staged.used
        return
    with app._writer(a.f.h):
        if damage == 'next_invocation':
            bound = comments.bind(a.f.h, a.proof, 'delivery-1', staged)
        else:
            proof = copy.deepcopy(a.proof)
            if damage == 'proof':
                proof['intent']['task_id'] = 'other'
            with pytest.raises(ValueError):
                comments.bind(a.f.w if damage == 'conn' else a.f.h, proof,
                              'other' if damage == 'delivery' else 'delivery-1', staged)
            assert staged.used
            return
    with app._writer(a.f.h):
        with pytest.raises(ValueError):
            comments.seen(a.f.h, a.proof, 'delivery-1', bound)


@pytest.mark.parametrize('damage', ['rows', 'individual', 'aggregate', 'unicode'])
def test_sql_source_bounds_precede_field_transfer(fleet, monkeypatch, damage):
    a = historical_operator(fleet)
    if damage == 'rows':
        monkeypatch.setattr(comments, 'MAX_ROWS', 0)
    else:
        monkeypatch.setattr(comments, 'MAX_BYTES', 5000)
        with operator_helpers.kb.write_txn(a.f.h):
            text = 'x' * 5001 if damage == 'individual' else ('😀' * 1400 if damage == 'unicode' else 'x' * 3000)
            a.f.h.execute("UPDATE task_comments SET body=? WHERE uid='comment-1'", (text,))
            if damage == 'aggregate':
                a.f.h.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind='operator_call_commented'", ('x' * 3000, a.f.target))
    statements = []
    a.f.h.set_trace_callback(statements.append)
    try:
        with pytest.raises(ValueError, match='source bounds'):
            comments.collect(a.f.h, a.hub, a.proof, 'delivery-1')
    finally:
        a.f.h.set_trace_callback(None)
    assert not any(s.startswith('SELECT uid,task_id') for s in statements)
    # The strict-equality preflight may transfer the individually bounded
    # comment projection before discovering aggregate operator-history overflow.
    assert sum(s.startswith('SELECT id,uid') for s in statements) <= (damage == 'aggregate')
    assert not a.hub.calls


def test_strict_equality_adds_no_historical_operator_or_network_dependency(fleet):
    a = historical_operator(fleet)
    a.proof['consume']['seen_comments'][0]['origin_gateway'] = 'worker-5'
    with operator_helpers.kb.write_txn(a.f.h):
        a.f.h.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind='operator_call_commented'",
                      ('x' * (comments.MAX_BYTES + 1), a.f.target))
    assert comments.collect(a.f.h, a.hub, a.proof, 'delivery-1') is None
    assert not a.hub.calls
