"""Sender claim/settlement use standalone requests, retaining consent and lease CAS."""
import json

import pytest

from hermes_cli.observability.shared_metrics_sender import SharedMetricsSender
from persistence.core.errors import StoreUnavailable
from tests.hermes_cli import test_shared_metrics_interval_batch as helpers

wired = helpers.wired
NOW = helpers.NOW


def seed(oracle, *, payload=None, identity=None):
    with oracle._connection() as db:
        db.execute("INSERT INTO send_consent_windows VALUES (?,?,NULL)",
                   ("2026-12-01T00:00:00Z", "2026-12-12T00:00:00Z"))
        db.execute("INSERT INTO package_outbox(package_id,period_start,period_end,payload_json,"
                   "created_at,exported_at,sent_install_id) VALUES (?,?,?,?,?,?,?)",
                   ("pkg", "2026-12-10T00:00:00Z", "2026-12-11T00:00:00Z",
                    payload if payload is not None else json.dumps({"install_id": "original"}),
                    "2026-12-11T00:00:00Z", "2026-12-11T00:00:00Z", identity))


def row(oracle):
    with oracle._connection() as db:
        return dict(db.execute("SELECT * FROM package_outbox WHERE package_id='pkg'").fetchone())


def sender(store):
    return SharedMetricsSender(store, "http://127.0.0.1:1", now=lambda: NOW)


@pytest.mark.parametrize("identity", [None, "", "frozen"])
def test_claim_freezes_identity_and_settlement_is_single_request(wired, identity):
    store, oracle, calls, _ = wired
    seed(oracle, identity=identity)
    client = sender(store)
    claim = client._claim_next(NOW, set())
    assert claim["derived"] == (identity or "original")
    assert claim["skip"] is False
    assert [c["read_only"] for c in calls] == [True, False]
    assert row(oracle)["send_attempts"] == 1
    assert row(oracle)["sent_install_id"] == claim["derived"]
    calls.clear()
    assert client._claim_next(NOW, set()) is None
    assert [c["read_only"] for c in calls] == [True]
    calls.clear()
    assert client._renew_claim("pkg", "superseded") is False
    assert client._renew_claim("pkg", claim["claim_token"]) is True
    client._mark("pkg", token="superseded", send_state="sent")
    assert row(oracle)["send_state"] == "pending"
    client._mark("pkg", token=claim["claim_token"], send_state="sent")
    assert row(oracle)["send_state"] == "sent"
    assert [c["read_only"] for c in calls] == [False] * 4


@pytest.mark.parametrize("payload,reason", [("bad", "unreadable payload"), ("[]", "payload is list"),
                                             ('{"install_id":" "}', "no usable install_id")])
def test_poisoned_package_is_rejected_without_claiming(wired, payload, reason):
    store, oracle, calls, _ = wired
    seed(oracle, payload=payload)
    assert sender(store)._claim_next(NOW, set()) == {"package_id": "pkg", "skip": True}
    result = row(oracle)
    assert result["send_state"] == "rejected"
    assert reason in result["last_error"]
    assert result["send_attempts"] == 0
    assert result["sent_install_id"] is None
    assert [c["read_only"] for c in calls] == [True, False]


@pytest.mark.parametrize("mutation", ["withdraw", "winner", "payload", "identity"])
def test_claim_rechecks_consent_lease_payload_and_identity(wired, mutation):
    store, oracle, calls, hook = wired
    seed(oracle)

    def race():
        hook["before_write"] = None
        with oracle._connection() as db:
            if mutation == "withdraw":
                db.execute("UPDATE send_consent_windows SET closed_at=opened_at")
            elif mutation == "winner":
                db.execute("UPDATE package_outbox SET next_attempt_at='2026-12-13T00:00:00Z',"
                           "claim_token='winner',send_attempts=1")
            elif mutation == "payload":
                db.execute("UPDATE package_outbox SET payload_json=?", (json.dumps({"install_id": "new"}),))
            else:
                db.execute("UPDATE package_outbox SET sent_install_id='new'")

    hook["before_write"] = race
    claim = sender(store)._claim_next(NOW, set())
    assert [c["read_only"] for c in calls][:3] == [True, False, True]
    if mutation in {"withdraw", "winner"}:
        assert claim is None
        assert row(oracle)["send_attempts"] == (1 if mutation == "winner" else 0)
    else:
        assert claim["derived"] == "new"
        assert row(oracle)["send_attempts"] == 1


def test_claim_lost_ack_never_rereads_or_replays(wired):
    store, oracle, calls, hook = wired
    seed(oracle)
    hook["lose_reply"] = True
    with pytest.raises(StoreUnavailable, match="unknown"):
        sender(store)._claim_next(NOW, set())
    assert [c["read_only"] for c in calls] == [True, False]
    assert row(oracle)["send_attempts"] == 1
    assert row(oracle)["claim_token"]


def test_claim_contention_is_bounded(wired):
    store, oracle, calls, hook = wired
    seed(oracle)
    tick = iter(range(8))

    def race():
        with oracle._connection() as db:
            db.execute("UPDATE package_outbox SET sent_install_id=?", (str(next(tick)),))

    hook["before_write"] = race
    with pytest.raises(StoreUnavailable, match="claim contention"):
        sender(store)._claim_next(NOW, set())
    assert len(calls) == 16
    assert row(oracle)["send_attempts"] == 0


def test_seen_package_is_excluded_without_mutation(wired):
    store, oracle, calls, _ = wired
    seed(oracle)
    assert sender(store)._claim_next(NOW, {"pkg"}) is None
    assert [c["read_only"] for c in calls] == [True]
    assert row(oracle)["send_attempts"] == 0
