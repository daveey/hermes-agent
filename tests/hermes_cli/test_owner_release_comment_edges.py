"""Unmasked historical-attribution seam controls; not additional composed HTTP proof."""
import copy
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_release_certificate as cert
from hermes_cli import kanban_release_comment_provenance as comments
from tests.hermes_cli import test_owner_release_comment_provenance as helpers

fleet = helpers.fleet


def _source(a):
    snapshot = cert.parse(comments._inventory(a.f.h, a.f.target))
    return snapshot['comments'][0], snapshot['events']


def test_collect_second_snapshot_can_become_strict_equal_without_creating_staging(fleet, monkeypatch):
    a = helpers.historical_operator(fleet)
    original = comments._inventory
    calls = []

    def read(conn, tid, *, with_events=True):
        value = original(conn, tid, with_events=with_events)
        calls.append(with_events)
        if len(calls) == 1:
            # Actual committed local update between the two independent read
            # reservations. It does not change the frozen/canonical inventory.
            assert not conn.in_transaction
            with kb.write_txn(conn):
                conn.execute("UPDATE task_comments SET origin_gateway='hub' WHERE uid='comment-1'")
        return value

    monkeypatch.setattr(comments, '_inventory', read)
    assert comments.collect(a.f.h, a.hub, a.proof, 'delivery') is None
    assert calls == [False, True]
    assert not a.hub.calls


@pytest.mark.parametrize('kind,other_key', [('operator_call_result', 'comment_id'),
                                          ('operator_call_commented', 'request_uid')])
def test_marker_and_result_kind_filters_remain_independent_when_payloads_overlap(fleet, kind, other_key):
    a = helpers.historical_operator(fleet)
    comment, events = _source(a)
    assert comments._operator(comment, events, 'hub', 'default')
    # Defensive private seam: ordinary producer shapes do not overlap. A
    # coherently extra field must not turn the opposite-kind event ambiguous.
    changed = copy.deepcopy(events)
    marker = next(e for e in changed if e['kind'] == 'operator_call_commented')
    request = json.loads(marker['payload'])['operator_request_uid']
    event = next(e for e in changed if e['kind'] == kind)
    payload = json.loads(event['payload'])
    payload[other_key] = comment['id'] if other_key == 'comment_id' else request
    event['payload'] = json.dumps(payload)
    assert comments._operator(comment, changed, 'hub', 'default')


@pytest.mark.parametrize('request_value', ['', 7])
def test_marker_request_validation_refuses_even_when_all_request_copies_agree(fleet, request_value):
    a = helpers.historical_operator(fleet)
    comment, events = _source(a)
    assert comments._operator(comment, events, 'hub', 'default')
    changed = copy.deepcopy(events)
    for event in changed:
        payload = json.loads(event['payload'])
        if event['kind'] == 'operator_call_commented':
            payload['operator_request_uid'] = request_value
        else:
            payload['request_uid'] = request_value
            payload['operator_delivery']['request_uid'] = request_value
        event['payload'] = json.dumps(payload)
    with pytest.raises(ValueError, match='caller/request differs'):
        comments._operator(comment, changed, 'hub', 'default')


def test_private_operator_seam_refuses_home_caller_even_when_origin_and_author_agree(fleet):
    a = helpers.historical_operator(fleet)
    comment, events = _source(a)
    assert comments._operator(comment, events, 'hub', 'default')
    comment['origin_gateway'] = 'hub'
    comment['author'] = 'hub/' + comment['author'].split('/', 1)[1]
    for event in events:
        payload = json.loads(event['payload'])
        if event['kind'] == 'operator_call_commented':
            payload['operator_caller']['gateway'] = 'hub'
        else:
            payload['caller']['gateway'] = 'hub'
            payload['operator_delivery']['caller_gateway'] = 'hub'
        event['payload'] = json.dumps(payload)
    # Direct defensive contract; collect already excludes this shape because
    # equality/origin-only comparison forces a foreign local origin.
    with pytest.raises(ValueError, match='historical operator attribution differs'):
        comments._operator(comment, events, 'hub', 'default')


def test_private_operator_seam_refuses_cross_task_event_without_sql_prefilter(fleet):
    a = helpers.historical_operator(fleet)
    comment, events = _source(a)
    assert comments._operator(comment, events, 'hub', 'default')
    events[0]['task_id'] = 'other-task'
    with pytest.raises(ValueError, match='historical operator attribution differs'):
        comments._operator(comment, events, 'hub', 'default')


def test_unicode_body_digest_matches_actual_operator_producer(fleet):
    a = helpers.historical_operator(fleet, text='Exact historical instruction — λ 😀 中文')
    observed = comments.collect(a.f.h, a.hub, a.proof, 'delivery')
    assert observed is not None
    assert len(a.hub.calls) == 3


def test_inventory_sorts_out_of_order_uids_and_handles_empty_tables():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('CREATE TABLE task_comments(id INTEGER PRIMARY KEY, uid TEXT, task_id TEXT, author TEXT, '
                     'body TEXT, created_at INTEGER, origin_gateway TEXT)')
        conn.execute('CREATE TABLE task_events(uid TEXT, task_id TEXT, kind TEXT, payload TEXT, '
                     'created_at INTEGER, origin_gateway TEXT, run_id INTEGER)')
        conn.commit()
        assert cert.parse(comments._inventory(conn, 't')) == dict(comments=[], events=[])
        conn.executemany('INSERT INTO task_comments VALUES (?, ?, ?, ?, ?, ?, ?)',
                         [(1, 'z', 't', 'a', 'b', 1, 'hub'), (2, 'a', 't', 'a', 'b', 1, 'hub')])
        conn.commit()
        rows = cert.parse(comments._inventory(conn, 't'))['comments']
        assert [r['uid'] for r in rows] == ['a', 'z']
        assert not conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize('deleted_at', [0, 2147483647])
def test_nonnull_deleted_timestamp_is_refused_independently_of_truthiness(fleet, deleted_at):
    a = helpers.historical_operator(fleet)
    with kb.write_txn(a.f.h):
        a.f.h.execute('ALTER TABLE task_comments ADD COLUMN deleted_at INTEGER')
        a.f.h.execute('UPDATE task_comments SET deleted_at=? WHERE uid=?', (deleted_at, 'comment-1'))
    with pytest.raises(ValueError, match='was deleted'):
        comments._inventory(a.f.h, a.f.target)
