"""Whole-file isolated owner_release_comment_provenance_guards controls."""
from __future__ import annotations

from tests.hermes_cli import owner_release_comment_provenance_guards_support as helpers
from tests.hermes_cli.owner_release_comment_provenance_guards_support import (
    DELIVERY,
    MARKER,
    RESULT,
    _collect,
    _edit,
    _event,
    _insert_comment,
    _refuses,
    _result_edit,
    cert,
    comments,
    copy,
    dataclasses,
    historical_operator,
    json,
    kb,
    pytest,
)

fleet = helpers.fleet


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
