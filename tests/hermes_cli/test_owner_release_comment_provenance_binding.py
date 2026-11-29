"""Whole-file isolated owner_release_comment_provenance_binding controls."""
from __future__ import annotations

from tests.hermes_cli import owner_release_comment_provenance_guards_support as helpers
from tests.hermes_cli.owner_release_comment_provenance_guards_support import (
    DELIVERY,
    RESULT,
    _collect,
    _context,
    _insert_comment,
    _insert_events,
    app,
    comments,
    contextlib,
    dataclasses,
    historical_operator,
    kb,
    pytest,
)

fleet = helpers.fleet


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
