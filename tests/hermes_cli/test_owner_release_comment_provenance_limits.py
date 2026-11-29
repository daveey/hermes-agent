"""Whole-file isolated owner_release_comment_provenance_limits controls."""
from __future__ import annotations

from tests.hermes_cli import owner_release_comment_provenance_guards_support as helpers
from tests.hermes_cli.owner_release_comment_provenance_guards_support import (
    MARKER,
    RESULT,
    _insert_comment,
    _insert_events,
    _source_total,
    cert,
    comments,
    historical_operator,
    kb,
    pytest,
)

fleet = helpers.fleet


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
