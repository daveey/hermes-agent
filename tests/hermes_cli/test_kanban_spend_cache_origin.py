"""A cache-read limit carried as ``unknown`` reads as its origin's when the card's history proves it. [daveey]

The chain replayed below is worker-a1 t_01a20f38f51ef156: an owning chat's ``spend-budget`` set 150M, a Board
reviewer grant written before the Board carried attribution recorded it as ``unknown``, and five later writers
copied that. The limit was then reached and no agent release could raise it (``budget_limit_in_force``).
"""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_spend_budget as budget
from hermes_cli import kanban_spend_cache_origin as origin
from tests.hermes_cli import test_kanban_release as rel
from tests.hermes_cli import test_kanban_scope_renewal as scope

board = scope.board
CAP = 150_000_000
RELEASE = 'hermes kanban release: 20 more runs (mandate comment 1)'

ORIGIN = {'runs': 20, 'cache_read_tokens': CAP, 'by': 'default', 'writer_kind': 'agent',
          'reason': 'Owning chat authorized sequential attribution'}
BOARD_GRANT = {'runs': 10, 'cache_read_tokens': CAP, 'by': 'kanban-spend-reviewer', 'reason': 'fixed ten',
               'writer_kind': 'system', 'cache_read_writer_kind': 'unknown'}
GRANT = {'runs': 5, 'cache_read_tokens': CAP, 'by': 'kanban-spend-reviewer', 'reason': 'bounded round',
         'writer_kind': 'agent', 'cache_read_writer_kind': 'unknown'}
KEPT = {'runs': 31, 'cache_read_tokens': CAP, 'by': 'default', 'reason': RELEASE, 'writer_kind': 'agent',
        'cache_read_writer_kind': 'unknown'}
FIRST = {'runs': 6, 'cache_read_tokens': None, 'by': 'kanban-spend-reviewer', 'reason': 'follow-up',
         'writer_kind': 'agent'}
PANEL = [FIRST, ORIGIN, BOARD_GRANT, GRANT, KEPT, {**KEPT, 'runs': 39}, {**GRANT, 'runs': 8}]


def card(board, chain):
    tid = kb.create_task(board, title='Carried cap', assignee='default')
    with kb.write_txn(board):
        for payload in chain:
            if isinstance(payload, str):
                board.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,1)",
                              (tid, budget.OVERRIDE_EVENT, payload))
            else:
                kb._append_event(board, tid, budget.OVERRIDE_EVENT, payload)
    return tid


def test_the_panel_chain_reads_agent(board):
    tid = card(board, PANEL)
    assert budget.cache_attribution(budget.card_override(board, tid)) == 'unknown'  # one event alone
    assert origin.resolve(board, tid) == 'agent'
    assert origin.resolve(board, card(board, PANEL[1:])) == 'agent'  # the origin is the card's first override


@pytest.mark.parametrize('chain', [
    # a person set it, a legacy grant carried it as unknown
    [FIRST, {**ORIGIN, 'by': 'david', 'writer_kind': 'human'}, BOARD_GRANT, GRANT],
    # the origin predates attribution
    [FIRST, {k: v for k, v in ORIGIN.items() if k != 'writer_kind'}, BOARD_GRANT, GRANT],
    # the origin is an agent release from before releases recorded the field (it may have kept a person's limit)
    [FIRST, {**ORIGIN, 'reason': RELEASE}, BOARD_GRANT, GRANT],
    # the agent event restated a number already in force under it: not the event that set it
    [{**ORIGIN, 'by': 'david', 'writer_kind': 'human'}, ORIGIN, BOARD_GRANT, GRANT],
    [{k: v for k, v in ORIGIN.items() if k != 'writer_kind'}, ORIGIN, GRANT],
    # a person in the chain restated the number: theirs now
    [FIRST, ORIGIN, BOARD_GRANT, {**KEPT, 'by': 'david', 'writer_kind': 'human'}, GRANT],
    [FIRST, ORIGIN, {**GRANT, 'cache_read_writer_kind': 'human'}, GRANT],
    # a carry over a different value carried nothing we can name
    [FIRST, {**ORIGIN, 'cache_read_tokens': CAP + 1}, BOARD_GRANT, GRANT],
    [FIRST, ORIGIN, {**BOARD_GRANT, 'cache_read_tokens': 1000}, GRANT],
    # a carry by a writer that recorded no kind, an unreadable event, an unreadable predecessor
    [FIRST, ORIGIN, {k: v for k, v in BOARD_GRANT.items() if k != 'writer_kind'}, GRANT],
    [FIRST, ORIGIN, '{not json', GRANT],
    [FIRST, ORIGIN, '[]', GRANT],
    ['{not json', ORIGIN, BOARD_GRANT, GRANT],
    # nothing but carries
    [BOARD_GRANT, GRANT],
    [GRANT],
])
def test_anything_short_of_a_proven_agent_origin_stays_unknown(board, chain):
    assert origin.resolve(board, card(board, chain)) == 'unknown'


def test_a_chain_longer_than_the_bound_stays_unknown(board):
    assert origin.resolve(board, card(board, [FIRST, ORIGIN] + [GRANT] * origin.MAX_CHAIN)) == 'agent'
    assert origin.resolve(board, card(board, [FIRST, ORIGIN] + [GRANT] * (origin.MAX_CHAIN + 1))) == 'unknown'
    # the origin sits at the bound with a person's same value under it: never read as the card's first override
    human = {**ORIGIN, 'by': 'david', 'writer_kind': 'human'}
    assert origin.resolve(board, card(board, [human, ORIGIN] + [GRANT] * origin.MAX_CHAIN)) == 'unknown'
    assert origin.resolve(board, card(board, [FIRST, human, ORIGIN] + [GRANT] * origin.MAX_CHAIN)) == 'unknown'


@pytest.mark.parametrize('value', [None, 0])
def test_a_carry_of_the_board_limit_or_none_is_not_walked(board, value):
    """An agent that deferred to the board limit (None) or set none (0), carried as ``unknown``, stays unknown."""
    chain = [ORIGIN, {**ORIGIN, 'cache_read_tokens': value}, {**GRANT, 'cache_read_tokens': value}]
    assert origin.resolve(board, card(board, chain)) == 'unknown'


def test_a_carry_over_an_agent_attributed_repair_stays_unknown(board):
    """The Board's spend_review_cache_repair records a kept value as ``cache_read_writer_kind: agent``. A later
    ``unknown`` carry over it is not walked past it: the repair is a carry, not the event that set the value."""
    repair = {**GRANT, 'cache_read_writer_kind': 'agent'}
    assert origin.resolve(board, card(board, [FIRST, repair, GRANT])) == 'unknown'
    assert origin.resolve(board, card(board, [FIRST, ORIGIN, repair, GRANT])) == 'unknown'


@pytest.mark.parametrize('newest', [
    {**ORIGIN, 'by': 'david', 'writer_kind': 'human'}, ORIGIN, {**GRANT, 'cache_read_writer_kind': 'human'},
    {**GRANT, 'cache_read_writer_kind': 'agent'}, {k: v for k, v in ORIGIN.items() if k != 'writer_kind'},
    {**ORIGIN, 'reason': RELEASE}, {**GRANT, 'cache_read_tokens': None}, {**GRANT, 'cache_read_tokens': 0},
])
def test_a_newest_override_that_is_not_a_carried_unknown_reads_as_before(board, newest):
    tid = card(board, [FIRST, ORIGIN, newest])
    assert origin.resolve(board, tid) == budget.cache_attribution(newest)


def test_no_override_reads_as_before(board):
    assert origin.resolve(board, card(board, [])) is None
    assert origin.resolve(board, card(board, ['{not json'])) is None


def stopped(board, monkeypatch, chain, used):
    """A scope-stopped card carrying ``chain``, written by the real writer (decision comments and all); only the
    Board's ``system`` grant, which no local writer records, is appended as the synced event it is."""
    tid, _, _ = scope.stopped(board, monkeypatch)
    scope.link(board, tid)
    for payload in chain:
        if payload.get('writer_kind') == 'system':
            with kb.write_txn(board):
                kb._append_event(board, tid, budget.OVERRIDE_EVENT, payload)
                kb.add_comment(board, tid, payload['by'], 'Released for the fixed ten-run round.', system=True)
            continue
        seen = board.execute("SELECT MAX(id) FROM task_comments WHERE task_id=?", (tid,)).fetchone()[0]
        budget.set_override(board, tid, runs=payload['runs'], cache_read_tokens=payload['cache_read_tokens'],
                            by=payload['by'], reason=payload['reason'], writer_kind=payload.get('writer_kind'),
                            cache_read_writer_kind=payload.get('cache_read_writer_kind'), seen=seen)
    assert [budget._limit_value(e.get('cache_read_tokens')) for e in events(board, tid)] == [
        budget._limit_value(p.get('cache_read_tokens')) for p in chain]
    rel.over_cache(monkeypatch, used)
    return tid


def events(board, tid):
    import json
    return [json.loads(row[0]) for row in board.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id", (tid, budget.OVERRIDE_EVENT))]


def test_an_agent_release_lifts_a_reached_limit_an_agent_set(board, monkeypatch):
    tid = stopped(board, monkeypatch, PANEL, 169_229_856)
    assert origin.resolve(board, tid) == 'agent'
    out = rel.as_owner(board, tid)
    if out.get('refusal') == 'budget_decision_unread':
        out = rel.as_owner(board, tid, seen=max(out['unread']))
    assert out['outcome'] == 'released', out
    newest = events(board, tid)[-1]
    assert newest['cache_read_tokens'] == 0 and newest['cache_read_writer_kind'] == 'agent'
    assert newest['writer_kind'] == 'agent' and newest['runs'] == out['budget_runs']
    assert len(events(board, tid)) == len(PANEL) + 1  # history is appended to, never rewritten
    assert [e['cache_read_tokens'] for e in events(board, tid)[1:-1]] == [CAP] * (len(PANEL) - 1)


@pytest.mark.parametrize('origin_event', [
    {**ORIGIN, 'by': 'david', 'writer_kind': 'human'},
    {k: v for k, v in ORIGIN.items() if k != 'writer_kind'},
    {**ORIGIN, 'reason': RELEASE},
])
def test_an_agent_release_still_refuses_a_reached_limit_a_person_may_have_set(board, monkeypatch, origin_event):
    tid = stopped(board, monkeypatch, [FIRST, origin_event] + PANEL[2:], 169_229_856)
    assert origin.resolve(board, tid) == 'unknown'
    out = rel.as_owner(board, tid)
    if out.get('refusal') == 'budget_decision_unread':
        before = rel.written(board, tid)
        out = rel.as_owner(board, tid, seen=max(out['unread']))
        assert rel.written(board, tid) == before
    assert out['refusal'] == 'budget_limit_in_force' and rel.status(board, tid) == 'triage'
    assert events(board, tid)[-1]['cache_read_tokens'] == CAP
    assert rel.run(board, tid)['outcome'] == 'released'  # a person still lifts it


def native(board, tid):
    """The native owner-release budget effect (``kanban_release_assemble._budget``) inside its writer txn."""
    from hermes_cli import kanban_release_assemble as assemble
    body = {'task_id': tid, 'runs': 6, 'note': '', 'intent_uid': 'intent-1', 'board': 'default',
            'actor': {'gateway': 'origin', 'profile': 'default', 'session': 'chat-1'}}
    with kb.write_txn(board):
        return assemble._budget(board, body, None)


def test_native_owner_release_keeps_a_carried_unknown_limit_the_board_validates(board, monkeypatch):
    """The Board's owner_release_apply reads only the newest override: it refuses a proposal that lifts a carried
    ``unknown`` cap (0) or re-attributes it (``agent``) with ``owner_release_budget``. The native path keeps it."""
    tid = card(board, PANEL)
    rel.over_cache(monkeypatch, 1_000_000)  # far below the limit
    native(board, tid)
    newest = events(board, tid)[-1]
    assert newest['cache_read_tokens'] == CAP and newest['cache_read_writer_kind'] == 'unknown'
    assert newest['writer_kind'] == 'agent' and len(events(board, tid)) == len(PANEL) + 1


def test_native_owner_release_still_refuses_a_reached_carried_unknown_limit(board, monkeypatch):
    from hermes_cli import kanban_release as release
    tid = card(board, PANEL)
    rel.over_cache(monkeypatch, 169_229_856)
    with pytest.raises(release._Refusal) as refused:
        native(board, tid)
    assert refused.value.code == 'budget_limit_in_force'
    assert len(events(board, tid)) == len(PANEL)  # nothing written
