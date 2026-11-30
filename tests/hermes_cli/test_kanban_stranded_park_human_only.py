"""A live owner never hides a human-only release: the Board's exhausted reviewer allowance. [daveey]

Operator case (adapter t_01a20fdfde58e6ba): a spend stop whose Board ten fresh-lease allowance is exhausted can only
be lifted by a person (``kanban_release._board_allowance`` refuses every agent authority ``allowance_exhausted``),
yet the stranded-park producer skipped it because a live chat owned the card, so no Desktop release offer existed.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_allowance_observation as observation
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_release
from hermes_cli import kanban_spend_allowance as allowance
from hermes_cli import kanban_spend_budget as budget
from hermes_cli import kanban_spend_decision as decision
from hermes_cli import kanban_stranded_park as stranded
from tests.hermes_cli import test_kanban_spend_allowance as allowance_fixtures
from tests.hermes_cli import test_kanban_spend_budget as helpers
from tests.hermes_cli import test_kanban_stranded_park as park

kanban_home = allowance_fixtures.kanban_home
primary = allowance_fixtures.primary
EXHAUSTED = {"state": "active", "runs": 10, "used": 10, "remaining": 0, "episode": "stop-1"}


@pytest.fixture
def own_gateway(primary, monkeypatch):
    """This gateway's name on a primary Board-synced board (only there can the Board hold an allowance)."""
    from hermes_cli import kanban_origin
    monkeypatch.setattr(kanban_origin, "gateway_names", lambda: (park.OWN, {park.OWN, "remote"}))
    with kb.write_txn(primary):
        primary.execute("CREATE TABLE IF NOT EXISTS task_chat_links (id INTEGER PRIMARY KEY, uid TEXT, "
                        "task_id TEXT NOT NULL, chat_gateway TEXT NOT NULL, chat_profile TEXT, chat_session TEXT "
                        "NOT NULL, kind TEXT NOT NULL, released INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)")
    return primary


def _board(monkeypatch, seen):
    """What the Board reports for the card's reviewer allowance (one authenticated read, faked here)."""
    calls = []

    def board_state(conn, task_id, **kw):
        assert not conn.in_transaction
        calls.append(task_id)
        return seen
    monkeypatch.setattr(observation, "board_state", board_state)
    return calls


def _answer(conn, tid):
    """The verified Desktop Unblock operation, delivered to this primary home (park._answer, own gateway id)."""
    from hermes_cli import kanban_card_answer as ca
    from hermes_cli import kanban_db_sync as sync
    home = sync.sync_state(conn)["gateway_id"]
    request = {"ownerGateway": home, "ownerProfile": "default", "board": "default", "task": tid,
               "generation": ca.snapshot(conn, tid)["generation"], "choice": "unblock",
               "operationId": "desktop-op-unblock"}
    return ca.apply(conn, request, owner_gateway=home, owner_profile="default", board="default",
                    verify_source=lambda req: {"gateway": "origin", "recorded": True, "answer": req})


def _allowance_stop_with_live_owner(conn, home):
    """The adapter's shape: a reviewer-released Board allowance whose ten fresh leases are spent, now stopped on its
    spend budget, owned by a live human chat and with no run."""
    tid = kb.create_task(conn, title="Adapter work", assignee="default")
    allowance_fixtures._override(conn, tid, runs=10, cache_read_tokens=None, runs_basis=allowance.BASIS,
                                 review_uid=allowance_fixtures.REVIEW, by="kanban-spend-reviewer")
    helpers._runs(conn, tid, 10)
    with kbc.write_txn(conn):  # the Board refused the eleventh lease: the stop the home records for it
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
        kb._append_event(conn, tid, decision.EVENT, {"reason": "Spend budget: allowance exhausted"})
    assert allowance.state(conn, tid) == allowance.BOARD and decision.pending(conn, tid)
    park._session(home, "owner-chat")
    park._link(conn, tid, park.OWN, None, "owner-chat")
    return tid


def test_live_owner_and_exhausted_allowance_gets_a_stamped_release_offer(kanban_home, own_gateway, monkeypatch):
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        assert stranded.live_owner(conn, tid, own=park.OWN, liveness=stranded.Liveness())
        _board(monkeypatch, EXHAUSTED)
        # The agent route really is closed: an agent release of this card refuses allowance_exhausted.
        assert stranded.human_only_stop(conn, tid)
        assert park._sweep(conn, now=park._later(3), cfg={}) == [tid]
        ask = json.loads(park._row(conn, tid)[2])
        assert ask["release_target"]["task"] == tid
        assert stranded.HUMAN_ONLY_NOTE in ask["evidence"]
        assert f"`hermes kanban release {tid}`" in ask["action"]
        assert kanban_release.offered(conn, tid, ask) == tid  # the home's own filed offer, exact episode
        (event,) = park._events(conn, tid, stranded.EVENT)
        assert event["release_target"] == ask["release_target"]
        # The owner chat link is untouched: nothing deleted, no fake inactivity.
        assert conn.execute("SELECT COUNT(*) FROM task_chat_links WHERE task_id=? AND chat_session='owner-chat' "
                            "AND released=0", (tid,)).fetchone()[0] == 1


@pytest.mark.parametrize("allowance_state", ["active", "invalidated"])
def test_the_desktop_click_is_the_human_release_with_its_receipt_and_home_effects(kanban_home, own_gateway,
                                                                                 monkeypatch, allowance_state):
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, {**EXHAUSTED, "state": allowance_state})
        from hermes_cli import kanban_release_offer as offers
        assert offers.offer_release(conn, tid)["outcome"] == "offered"
        from hermes_cli import kanban_scope_renewal_cli as renewal_cli
        renewals = []

        def board_renewal(conn_, task_id, **kw):  # the canonical Board op (its own suites cover the wire)
            renewals.append((task_id, kw["writer"], kw["allowance_only"]))
            return {}
        monkeypatch.setattr(renewal_cli, "renew", board_renewal)
        receipt = _answer(conn, tid)
        # The Board allowance is retired only by the human renewal the click is: writer is the Desktop operation.
        assert renewals == [(tid, kanban_release.human_writer("desktop-operation:desktop-op-unblock"), True)]
        assert receipt["operationId"] == "desktop-op-unblock" and receipt["choice"] == "unblock"
        task = kb.get_task(conn, tid)
        from hermes_cli.kanban_open_asks import card_is_open_human_ask
        assert task.status == "ready" and not decision.pending(conn, tid)
        assert not card_is_open_human_ask(*park._row(conn, tid))  # the red ask is gone with the stop
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='card_answer_released'",
                            (tid,)).fetchone()[0] == 1
        written = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='commented'", (tid,))]
        assert any(p.get("writer_kind") == "human" for p in written)
        (mandate,) = [r[0] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id=? AND body LIKE 'Released to finish%'", (tid,))]
        assert mandate.endswith("Desktop Unblock, operation desktop-op-unblock")


@pytest.mark.parametrize("seen", [
    {**EXHAUSTED, "remaining": 3, "used": 7},  # agent-renewable: the owner's own release keeps the Board's leases
    None,                                       # unreadable Board: never proof of exhaustion
    {},                                         # the Board holds no allowance
    {**EXHAUSTED, "state": "invalidated"},      # the owning chat can supersede with a verified instruction
])
def test_a_live_owner_still_owns_every_stop_that_is_not_human_only(kanban_home, own_gateway, monkeypatch, seen):
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, seen)
        assert not stranded.human_only_stop(conn, tid)
        assert park._sweep(conn, now=park._later(3), cfg={}) == []
        assert park._row(conn, tid)[2] is None


def test_explicit_offer_never_files_an_unreadable_allowance_release(kanban_home, own_gateway, monkeypatch):
    from hermes_cli import kanban_release_offer as offers
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    _board(monkeypatch, None)
    with pytest.raises(offers.OfferRefused) as caught:
        offers.offer_release(conn, tid)
    assert caught.value.code == "allowance_unreadable"
    assert park._row(conn, tid)[2] is None
    assert park._events(conn, tid, stranded.EVENT) == []


def test_an_ordinary_live_owned_park_never_reads_the_board(kanban_home, own_gateway, monkeypatch):
    for conn in (own_gateway,):
        tid = park._parked(conn)
        park._session(kanban_home, "live-chat")
        park._link(conn, tid, park.OWN, None, "live-chat")
        calls = _board(monkeypatch, EXHAUSTED)
        assert park._sweep(conn, now=park._later(3), cfg={}) == [] and calls == []


def test_a_stale_episode_offer_is_no_release(kanban_home, own_gateway, monkeypatch):
    """The offer names the stop it was filed for; once that stop is gone the click is a plain unblock."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, EXHAUSTED)
        assert park._sweep(conn, now=park._later(3), cfg={}) == [tid]
        ask = json.loads(park._row(conn, tid)[2])
        stale = {**ask, "release_target": {**ask["release_target"], "episode": "some-earlier-stop"}}
        assert kanban_release.offered(conn, tid, stale) is None


def test_agent_written_metadata_cannot_forge_the_offer(kanban_home, own_gateway, monkeypatch):
    """A release_target an agent writes into the ask (block/comment metadata) is stripped or unattested."""
    from hermes_cli.kanban_human_request import validate_human_request
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, EXHAUSTED)
        forged = {"action": "Unblock = release; archive = drop it.", "why_human": "x", "interaction": "approval",
                  "scope": "s", "evidence": "e", "release_target": {"task": tid, "episode": "stop-1"}}
        assert "release_target" not in (validate_human_request(forged) or {})
        current = kanban_release._pending_stop(conn, tid)
        stamped = {**forged, "release_target": current}
        assert kanban_release.offered(conn, tid, stamped) is None  # no home-filed escalation event carries it


def test_an_agent_release_still_refuses_the_exhausted_allowance(kanban_home, own_gateway, monkeypatch):
    """The ten-lease boundary stands: the offer only routes the click to the human release."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, EXHAUSTED)
        from tests.hermes_cli import test_kanban_allowance_supersession as supersession
        for authority in ("chat", "delegate", "creator_task", "human"):
            assert supersession._refusal(conn, supersession._state(tid, supersession.AGENT, authority)) \
                == "allowance_exhausted", authority
        assert kb.get_task(conn, tid).status == "triage"


def _nothing_filed(conn, tid):
    assert park._row(conn, tid)[2] is None  # no ask written
    assert park._events(conn, tid, stranded.EVENT) == []
    assert conn.execute("SELECT COUNT(*) FROM task_chat_links WHERE task_id=? AND kind='shepherd'",
                        (tid,)).fetchone()[0] == 0  # no desk link either
    assert conn.execute("SELECT COUNT(*) FROM task_chat_links WHERE task_id=? AND chat_session='owner-chat' "
                        "AND released=0", (tid,)).fetchone()[0] == 1


def test_a_containment_hold_keeps_a_live_owned_human_only_stop_with_its_owner(kanban_home, own_gateway, monkeypatch):
    """Contained: no release can be offered, so the live owner keeps it; no escalation, desk subscription or link."""
    from hermes_cli import kanban_containment_connections as containment
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, EXHAUSTED)
        monkeypatch.setattr(containment, "held", lambda conn_, task_id: task_id == tid)
        assert stranded.human_only_stop(conn, tid)
        cfg = {"kanban": {"triage_owner_chat": park.DESK}}
        assert park._sweep(conn, now=park._later(3), cfg=cfg) == []
        _nothing_filed(conn, tid)


def test_a_safety_restricted_live_owned_stop_gets_no_offerless_red_ask(kanban_home, own_gateway, monkeypatch):
    """Restricted: the brief carries no release offer, so nothing is filed and the live owner keeps the card."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, EXHAUSTED)
        stop = decision.pending_episode(conn, tid)
        assert stop is not None
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "decision_hold_restricted",
                             {"cause": "safety_refusal", "episode": stop.get("uid") or str(stop["id"])})
        assert kanban_release.offer(conn, tid) is None
        assert stranded.human_only_stop(conn, tid)  # still human-only: only the missing offer stops the filing
        cfg = {"kanban": {"triage_owner_chat": park.DESK}}
        assert park._sweep(conn, now=park._later(3), cfg=cfg) == []
        _nothing_filed(conn, tid)


def _over_cache(monkeypatch, conn, tid: str, extra: int = 1):
    """The cartpole card's shape (t_01a216ed277893e9): its cache-read spend is past the board limit it inherits,
    and an earlier scope stop fixed its accounting floor, so the limit counts the current window."""
    real = budget.spend

    def spend(conn, task, **kw):
        spent = real(conn, task, **kw)
        return spent._replace(tokens={**spent.tokens, "cache_read_tokens": budget.limits().cache_read_tokens + extra})
    monkeypatch.setattr(budget, "spend", spend)
    # An earlier, renewed scope stop fixed the card's accounting floor, so its limit counts the current window
    # (kanban_spend_budget.limit_window); that window reading alone is faked here.
    real_window = budget.limit_window
    monkeypatch.setattr(budget, "limit_window", lambda c, task: "current" if task == tid else real_window(c, task))
    assert budget.limit_window(conn, tid) == "current"


RENEWABLE = {**EXHAUSTED, "remaining": 3, "used": 7}


def test_a_cache_limit_an_agent_may_not_raise_is_human_only_too(kanban_home, own_gateway, monkeypatch):
    """Board leases left, but the cache-read limit is used up: every agent release refuses budget_limit_in_force,
    so the live owner gets the stamped human release offer, and the click is the human release that lifts it."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, RENEWABLE)
        _over_cache(monkeypatch, conn=conn, tid=tid)
        from tests.hermes_cli import test_kanban_allowance_supersession as supersession
        agent = supersession._state(tid, supersession.AGENT, "chat")
        kanban_release._board_allowance(conn, agent)  # Board leases left: the allowance itself allows it
        assert agent.keep_allowance
        with pytest.raises(kanban_release.Refusal) as caught:
            kanban_release._budget_plan(conn, agent)
        assert caught.value.code == "budget_limit_in_force"
        assert kanban_release.agent_cache_limit_in_force(conn, tid)
        assert stranded.human_only_stop(conn, tid) == stranded.CACHE_LIMIT_NOTE
        assert park._sweep(conn, now=park._later(3), cfg={}) == [tid]
        ask = json.loads(park._row(conn, tid)[2])
        assert ask["release_target"]["task"] == tid and stranded.CACHE_LIMIT_NOTE in ask["evidence"]
        assert kanban_release.offered(conn, tid, ask) == tid
        from hermes_cli import kanban_scope_renewal_cli as renewal_cli
        monkeypatch.setattr(renewal_cli, "renew", lambda conn_, task_id, **kw: {})
        receipt = _answer(conn, tid)
        task = kb.get_task(conn, tid)
        assert receipt["choice"] == "unblock" and task is not None and task.status == "ready"
        assert not decision.pending(conn, tid)
        assert budget.card_limits(conn, tid, budget.limits()).cache_read_tokens == 0  # the person lifted it


@pytest.mark.parametrize("seen", [None, {**EXHAUSTED, "state": "invalidated"}])
def test_a_cache_limit_with_an_unreadable_or_invalidated_board_is_not_offered(kanban_home, own_gateway,
                                                                              monkeypatch, seen):
    """Unknown state is not offered; invalidated recovery stays with the live owner unless explicitly offered."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, seen)
        _over_cache(monkeypatch, conn=conn, tid=tid)
        assert stranded.human_only_stop(conn, tid) is None
        assert park._sweep(conn, now=park._later(3), cfg={}) == [] and park._row(conn, tid)[2] is None


@pytest.mark.parametrize("target", [None, "another-card"])
def test_only_the_held_target_is_classified(kanban_home, own_gateway, monkeypatch, target):
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    calls = _board(monkeypatch, EXHAUSTED)
    monkeypatch.setattr(kanban_release, "held", lambda c, t: target)
    assert stranded.human_only_stop(conn, tid) is None
    assert calls == []


def test_no_classification_inside_a_write_transaction(kanban_home, own_gateway, monkeypatch):
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    calls = _board(monkeypatch, EXHAUSTED)
    _over_cache(monkeypatch, conn, tid)
    with kb.write_txn(conn):
        assert stranded.human_only_stop(conn, tid) is None
    assert calls == []


def test_non_board_basis_is_not_reported_as_exhausted(kanban_home, own_gateway, monkeypatch):
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    calls = _board(monkeypatch, EXHAUSTED)
    monkeypatch.setattr(allowance, "state", lambda c, t: "not-board")
    assert stranded.human_only_stop(conn, tid) is None
    assert calls == [tid]


@pytest.mark.parametrize("agent,override,attribution,cache,used,window,expected", [
    (True, True, "human", None, 100, "current", (True, 100, True)),
    (False, True, "human", None, 100, "current", (False, 100, True)),
    (True, False, "human", None, 100, "current", (False, 100, True)),
    (True, True, "agent", None, 100, "current", (False, 100, True)),
    (True, True, "human", 50, 50, "current", (True, 50, True)),
    (True, True, "human", 0, 100, "current", (True, 0, False)),
    (True, True, "human", None, 99, "current", (True, 100, False)),
    (True, True, "human", None, 100, "lifetime", (True, 100, False)),
])
def test_cache_limit_reading_branches(own_gateway, monkeypatch, agent, override, attribution, cache, used, window,
                                      expected):
    from types import SimpleNamespace
    prior = {"cache_read_tokens": cache}
    monkeypatch.setattr(budget, "card_override", lambda c, t: prior)
    monkeypatch.setattr(budget, "spend", lambda c, t: SimpleNamespace(tokens={"cache_read_tokens": used}))
    monkeypatch.setattr(budget, "override_set", lambda p: override)
    monkeypatch.setattr(budget, "cache_attribution", lambda p: attribution)
    monkeypatch.setattr(budget, "limits", lambda: SimpleNamespace(cache_read_tokens=100))
    monkeypatch.setattr(budget, "limit_window", lambda c, t: window)
    result = kanban_release._cache_limit(own_gateway, "fixture", agent=agent)
    assert (result[2], result[4], result[6]) == expected
    assert kanban_release.agent_cache_limit_in_force(own_gateway, "fixture") == (
        override and attribution != "agent" and expected[2])


def test_no_allowance_history_does_not_read_board(kanban_home, own_gateway, monkeypatch):
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    calls = _board(monkeypatch, EXHAUSTED)
    monkeypatch.setattr(allowance, "history", lambda c, t: False)
    assert stranded.human_only_stop(conn, tid) is None
    assert calls == []


def test_empty_board_still_allows_cache_limit_classification(kanban_home, own_gateway, monkeypatch):
    conn = own_gateway
    tid = _allowance_stop_with_live_owner(conn, kanban_home)
    _board(monkeypatch, {})
    _over_cache(monkeypatch, conn, tid)
    assert stranded.human_only_stop(conn, tid) == stranded.CACHE_LIMIT_NOTE


def test_an_agent_set_cache_limit_stays_with_the_live_owner(kanban_home, own_gateway, monkeypatch):
    """A limit an agent set is one an agent release may replace: not human-only, the owner keeps the card."""
    for conn in (own_gateway,):
        tid = _allowance_stop_with_live_owner(conn, kanban_home)
        _board(monkeypatch, RENEWABLE)
        _over_cache(monkeypatch, conn=conn, tid=tid)
        monkeypatch.setattr(budget, "cache_attribution", lambda prior: "agent")
        assert not kanban_release.agent_cache_limit_in_force(conn, tid)
        assert stranded.human_only_stop(conn, tid) is None
        assert park._sweep(conn, now=park._later(3), cfg={}) == [] and park._row(conn, tid)[2] is None
