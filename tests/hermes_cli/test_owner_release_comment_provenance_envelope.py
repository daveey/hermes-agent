"""Whole-file isolated owner_release_comment_provenance_envelope controls."""
from __future__ import annotations

from tests.hermes_cli import owner_release_comment_provenance_guards_support as helpers
from tests.hermes_cli.owner_release_comment_provenance_guards_support import (
    MARKER,
    RESULT,
    _collect,
    _event,
    _remote_reply,
    _remote_reply_uid,
    historical_operator,
    pytest,
)

fleet = helpers.fleet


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
