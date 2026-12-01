"""Comprehensive unit tests for standing release delegation (Card 6 / t_01a2256f1ef821c1)."""
from __future__ import annotations

import json
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_standing_release as sr

SECRET = b"test-authenticated-human-custody-key"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db()
    with kbc.connect_closing() as c:
        yield c


def _signed_receipt(action: str, op_id: str, policy: sr.StandingPolicy, *, now: float = 1_800_000_000.0,
                    target_grant_id: str = "", secret: bytes = SECRET, **overrides) -> dict:
    r = {
        "actor_kind": "human",
        "recorded": True,
        "action": action,
        "operation_id": op_id,
        "policy_digest": sr.policy_digest(policy),
        "recorded_at": int(now),
        "source_gateway": "macbook",
        "source_profile": "default",
        "source_session": "20261129_030545_2d905f",
        "target_grant_id": target_grant_id,
    }
    r.update(overrides)
    r["proof_hmac"] = sr.sign_human_source_receipt(r, secret=secret)
    return r


def _triaged_card(conn, title: str = "Eligible stopped card") -> str:
    tid = kb.create_task(conn, title=title, assignee="default")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
    return tid


# --- Acceptance 1: Authenticated one-time grant create/revoke, anti-forgery/stale/replay/mutation/race ---


def test_authenticated_grant_create_and_revoke_blocks_forged_stale_replayed_mutated_sources(conn):
    now = 1_800_000_000.0
    pol = sr.StandingPolicy()

    # Forged signature refused
    forged = _signed_receipt("create_grant", "op-forged", pol, now=now, secret=b"wrong-key")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                        human_receipt=forged, policy=pol, now=now, secret=SECRET)
    assert exc.value.code == "forged_source"

    # Terminal/agent masquerade refused
    agent_masq = _signed_receipt("create_grant", "op-agent", pol, now=now, actor_kind="agent")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                        human_receipt=agent_masq, policy=pol, now=now, secret=SECRET)
    assert exc.value.code == "not_human_source"

    # Stale receipt refused
    stale = _signed_receipt("create_grant", "op-stale", pol, now=now - sr.MAX_RECEIPT_AGE_S - 10)
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                        human_receipt=stale, policy=pol, now=now, secret=SECRET)
    assert exc.value.code == "stale_source"

    # Mutated policy digest refused
    mutated = _signed_receipt("create_grant", "op-mut", pol, now=now)
    mutated["policy_digest"] = "0" * 64
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                        human_receipt=mutated, policy=pol, now=now, secret=SECRET)
    assert exc.value.code == "mutated_source"

    # Valid authenticated create succeeds
    good = _signed_receipt("create_grant", "op-create-1", pol, now=now)
    created = sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                              human_receipt=good, policy=pol, now=now, secret=SECRET)
    assert created["actor_kind"] == "agent"
    assert created["policy_digest"] == sr.policy_digest(pol)

    # Replaying the exact same create receipt is refused
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.create_grant(conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
                        human_receipt=good, policy=pol, now=now + 1, secret=SECRET)
    assert exc.value.code == "replayed_source"

    # Revoke succeeds once, cancels pending reservations, and fences subsequent releases
    tid = _triaged_card(conn)
    rel = sr.evaluate_and_release(
        conn, grant_id=created["grant_id"], actor_gateway="hub", actor_profile="default",
        actor_session="desk-1", task_id=tid, episode="ep-1", provider="openai", model="gpt-5", now=now + 5,
    )
    assert rel["actor_kind"] == "agent" and rel["runs"] == 10
    rev_rcpt = _signed_receipt("revoke_grant", "op-revoke-1", pol, now=now + 10, target_grant_id=created["grant_id"])
    rev = sr.revoke_grant(conn, grant_id=created["grant_id"], human_receipt=rev_rcpt, now=now + 10, secret=SECRET)
    assert rev["cancelled_reservations"] == 1

    # Post-revocation release attempt MUST fail closed
    tid2 = _triaged_card(conn, "Second card")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=created["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=tid2, episode="ep-2", provider="openai", model="gpt-5", now=now + 15,
        )
    assert exc.value.code == "grant_revoked"


# --- Acceptance 2 & 3: Fixed 10 runs, rolling 24h cap & 3rd-stop escalation, audit trail, producer helper ---


def test_three_stop_escalation_and_audit_keeps_agent_identity(conn):
    now = 1_800_000_000.0
    pol = sr.StandingPolicy()
    grant = sr.create_grant(
        conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
        human_receipt=_signed_receipt("create_grant", "op-c2", pol, now=now), policy=pol, now=now, secret=SECRET,
    )
    tid = _triaged_card(conn)

    # Producer helper sees eligible delegation before stop 1.
    assert sr.can_delegate_instead_of_human_ask(
        conn, task_id=tid, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
        provider="openai", model="gpt-5", now=now + 1,
    ) == grant["grant_id"]

    # Stop 1 -> delegated release #1 (triage -> ready, audited as actor_kind='agent')
    r1 = sr.evaluate_and_release(
        conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
        actor_session="desk-1", task_id=tid, episode="ep-1", provider="openai", model="gpt-5", now=now + 10,
    )
    assert r1["new_status"] == "ready" and r1["runs"] == 10 and r1["actor_kind"] == "agent"
    assert kb.get_task(conn, tid).status == "ready"
    ev = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='standing_release_applied'", (tid,)).fetchone()
    payload = json.loads(ev[0])
    assert payload["actor_kind"] == "agent" and payload["grant_id"] == grant["grant_id"] and payload["episode"] == "ep-1"

    # Duplicate episode refused
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=tid, episode="ep-1", provider="openai", model="gpt-5", now=now + 20,
        )
    assert exc.value.code == "episode_already_released"

    # Stop 2 -> delegated release #2
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
    r2 = sr.evaluate_and_release(
        conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
        actor_session="desk-1", task_id=tid, episode="ep-2", provider="openai", model="gpt-5", now=now + 30,
    )
    assert r2["new_status"] == "ready"

    # Stop 3 (third recurring stop in rolling 24h) -> escalates to David BEFORE renewal!
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='triage' WHERE id=?", (tid,))
    assert sr.can_delegate_instead_of_human_ask(
        conn, task_id=tid, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
        provider="openai", model="gpt-5", now=now + 40,
    ) is None
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=tid, episode="ep-3", provider="openai", model="gpt-5", now=now + 40,
        )
    assert exc.value.code == "third_stop_escalation_required"
    assert kb.get_task(conn, tid).status == "triage"
    esc = conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='standing_release_escalated'", (tid,)).fetchone()
    assert esc is not None


# --- Acceptance 3: Fleet $20/UTC-day spend cap, unknown pricing fail-closed, UTC midnight rollover ---


def test_fleet_daily_budget_unknown_pricing_and_utc_rollover(conn):
    day1 = 1_800_000_000.0  # UTC day 1
    day2 = day1 + 86_400.0  # next UTC day
    pol = sr.StandingPolicy()
    grant = sr.create_grant(
        conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
        human_receipt=_signed_receipt("create_grant", "op-c3", pol, now=day1), policy=pol, now=day1, secret=SECRET,
    )

    # Unknown pricing MUST fail closed
    t0 = _triaged_card(conn, "Unknown model card")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=t0, episode="ep-u", provider="mystery", model="unknown-9", now=day1 + 1,
        )
    assert exc.value.code == "unknown_pricing"

    # claude-opus-5-5 = $0.75/run * 10 runs = $7.50 per release -> 2 releases = $15.00 OK, 3rd = $22.50 > $20.00 REFUSED!
    for i in range(2):
        tid = _triaged_card(conn, f"Opus card {i}")
        res = sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=tid, episode=f"ep-{i}",
            provider="anthropic", model="claude-opus-5-5", now=day1 + 10 + i,
        )
        assert res["reserved_usd"] == 7.5
    t_over = _triaged_card(conn, "Over $20 cap")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=t_over, episode="ep-over",
            provider="anthropic", model="claude-opus-5-5", now=day1 + 50,
        )
    assert exc.value.code == "fleet_budget_exceeded"

    # Next UTC day opens a fresh $20 bucket cleanly!
    res_next_day = sr.evaluate_and_release(
        conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
        actor_session="desk-1", task_id=t_over, episode="ep-over-day2",
        provider="anthropic", model="claude-opus-5-5", now=day2 + 10,
    )
    assert res_next_day["ok"] is True
    assert res_next_day["utc_day"] != sr.utc_day_key(day1)


# --- Acceptance 3: Every hard exclusion fails closed ---


@pytest.mark.parametrize("exclusion", sorted(sr.HARD_EXCLUSIONS))
def test_every_hard_exclusion_fails_closed(conn, exclusion):
    now = 1_800_000_000.0
    pol = sr.StandingPolicy()
    grant = sr.create_grant(
        conn, actor_gateway="hub", actor_profile="default", actor_session="desk-1",
        human_receipt=_signed_receipt("create_grant", f"op-ex-{exclusion}", pol, now=now),
        policy=pol, now=now, secret=SECRET,
    )
    tid = _triaged_card(conn, f"Excluded {exclusion}")
    with pytest.raises(sr.DelegationRefused) as exc:
        sr.evaluate_and_release(
            conn, grant_id=grant["grant_id"], actor_gateway="hub", actor_profile="default",
            actor_session="desk-1", task_id=tid, episode="ep-ex",
            provider="openai", model="gpt-5", stop_flags={exclusion: True}, now=now + 5,
        )
    assert exc.value.code == exclusion
    assert kb.get_task(conn, tid).status == "triage"
