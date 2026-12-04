"""Real inline drain with private durable custody, restart and uncertainty fences."""
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hermes_constants import get_hermes_home
from hermes_cli.producer_completions import InlineCompletionConsumer, UncertainCompletion
from persistence import ProfileScope, AuthorityRefusal, StoreUnavailable
from persistence.authority.completions import (
    ClaimedCompletion, CompletionReceipt, CompletionStatus, OwnerView, RegisteredOwner,
)


class Queue:
    def __init__(self):
        self.incarnation = "11111111-1111-4111-8111-111111111111"
        self.status = None
        self.effects = []
        self.fail_claim = self.fail_ack = False
        self.generation_changed = False
        self.registered = []

    def register_owner(self, **kw):
        self.registered.append(kw)
        if kw["owner_token"] not in (None, "secret"):
            raise AuthorityRefusal("inline_owner_mismatch")
        owner = OwnerView("work", "root", kw["session_id"], kw["runtime_id"],
                          self.incarnation, "2099-01-01T00:00:00Z", False)
        return RegisteredOwner(owner, "secret")

    def admit(self):
        receipt = CompletionReceipt("receipt", "work", "producer", "s", "root",
                                    self.incarnation, "a" * 64, 1)
        self.status = CompletionStatus(receipt, "queued", None)

    def renew_owner(self, **kw):
        if self.generation_changed:
            raise AuthorityRefusal("inline_owner_generation_changed")

    def release_owner(self, **kw):
        self.incarnation = "released"

    def pending(self, **kw):
        if self.generation_changed:
            raise AuthorityRefusal("inline_owner_generation_changed")
        return () if self.status is None or self.status.state == "acked" else (self.status,)

    def claim(self, *, credential, producer_id, claim_id):
        if self.status.claim_id not in (None, claim_id):
            raise AuthorityRefusal("completion_claim_conflict")
        self.status = replace(self.status, state="claimed", claim_id=claim_id)
        if self.fail_claim:
            self.fail_claim = False
            raise StoreUnavailable("lost claim reply")
        return ClaimedCompletion(self.status.receipt, "claimed", claim_id, {"text": "completed"})

    def ack(self, **kw):
        if self.fail_ack:
            self.fail_ack = False
            raise StoreUnavailable("lost ACK reply")
        self.status = replace(self.status, state="acked")


@pytest.fixture
def runtime(tmp_path):
    queue = Queue()
    store = SimpleNamespace(scope=ProfileScope(tmp_path, "work"), completions=queue)
    return store, queue


def register(consumer):
    consumer.register(expected_revision=7, expected_generation=3, expected_incarnation=None)


def test_actual_drain_wakes_callback_in_profile_and_recovers_lost_ack(runtime):
    store, queue = runtime
    observed = []
    def deliver(item):
        observed.append((item.receipt.receipt_id, item.payload, get_hermes_home()))
    with InlineCompletionConsumer(store, session_id="s", deliver=deliver) as consumer:
        register(consumer)
        queue.admit()
        queue.fail_ack = True
        with pytest.raises(StoreUnavailable):
            consumer.poll()
        assert observed == [("receipt", {"text": "completed"}, store.scope.profile_dir)]
        path = consumer.journal
        credential = json.loads(path.read_text())["credential"]
        assert path.stat().st_mode & 0o777 == 0o600
    with InlineCompletionConsumer(store, session_id="s", deliver=deliver) as successor:
        assert successor.poll() == 1
        assert queue.status.state == "acked"
        assert len(observed) == 1
        assert json.loads(path.read_text())["credential"] == credential
        successor.close()


def test_lost_claim_response_replays_same_durable_claim_without_duplicate(runtime):
    store, queue = runtime
    effects = []
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)
        queue.admit()
        queue.fail_claim = True
        with pytest.raises(StoreUnavailable):
            consumer.poll()
        claim = queue.status.claim_id
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as successor:
        assert successor.poll() == 1
    assert queue.status.claim_id == claim
    assert len(effects) == 1


def test_uncertain_execution_never_reexecutes_after_restart(runtime):
    store, queue = runtime
    effects = []
    def crash(item):
        effects.append(item.receipt.receipt_id)
        raise RuntimeError("uncertain effect")
    with InlineCompletionConsumer(store, session_id="s", deliver=crash) as consumer:
        register(consumer)
        queue.admit()
        with pytest.raises(RuntimeError, match="uncertain effect"):
            consumer.poll()
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as successor:
        with pytest.raises(UncertainCompletion, match="receipt"):
            successor.poll()
    assert effects == ["receipt"]
    assert queue.status.state == "claimed"


def test_unowned_claim_and_generation_change_fail_closed(runtime):
    store, queue = runtime
    effects = []
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)
        queue.admit()
        queue.status = replace(queue.status, state="claimed", claim_id="foreign")
        with pytest.raises(UncertainCompletion):
            consumer.poll()
        queue.generation_changed = True
        with pytest.raises(AuthorityRefusal):
            consumer.poll()
    assert effects == []


def test_run_polls_durable_queue_and_stops_without_human_input(runtime):
    store, queue = runtime
    stop = threading.Event()
    effects = []
    def deliver(item):
        effects.append(item.receipt.receipt_id)
        stop.set()
    with InlineCompletionConsumer(store, session_id="s", deliver=deliver) as consumer:
        register(consumer)
        queue.admit()
        consumer.run(stop)
        assert effects == ["receipt"]
        with pytest.raises(ValueError):
            consumer.run(stop, poll_seconds=0)


def test_journal_profile_and_physical_session_are_fenced(runtime):
    store, queue = runtime
    with InlineCompletionConsumer(store, session_id="s", deliver=lambda _: None) as consumer:
        register(consumer)
        path = consumer.journal
        consumer.session_id = "reset"
        with pytest.raises(RuntimeError, match="physical session changed"):
            consumer.poll()
    other = SimpleNamespace(scope=ProfileScope(store.scope.profile_dir, "other"), completions=queue)
    with pytest.raises(ValueError, match="another profile"):
        with InlineCompletionConsumer(other, session_id="s", journal=path, deliver=lambda _: None):
            pass


def test_unentered_and_unregistered_consumer_never_executes(runtime):
    store, _queue = runtime
    consumer = InlineCompletionConsumer(store, session_id="s", deliver=lambda _: None)
    with pytest.raises(RuntimeError, match="not entered"):
        register(consumer)
    with pytest.raises(RuntimeError, match="not entered"):
        consumer.poll()
    with consumer:
        with pytest.raises(RuntimeError, match="not registered"):
            consumer.poll()


def test_renewal_refusal_during_claim_prevents_delivery_and_preserves_retry(runtime, monkeypatch):
    store, queue = runtime
    effects = []
    claim_started, renewal_failed = threading.Event(), threading.Event()
    original_claim = queue.claim

    def delayed_claim(**kwargs):
        claimed = original_claim(**kwargs)
        claim_started.set()
        assert renewal_failed.wait(5)
        return claimed

    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)

        def refuse_renewal(credential, stop):
            assert claim_started.wait(5)
            consumer._renewal_error = AuthorityRefusal("inline_owner_missing_or_expired")
            renewal_failed.set()

        monkeypatch.setattr(consumer, "_renew_loop", refuse_renewal)
        monkeypatch.setattr(queue, "claim", delayed_claim)
        queue.admit()
        with pytest.raises(AuthorityRefusal, match="inline_owner_missing_or_expired"):
            consumer.poll()
        assert effects == []
        record = json.loads(consumer.journal.read_text())["claims"]["receipt"]
        assert record["phase"] == "claiming"
        assert queue.status.state == "claimed"
        assert queue.status.claim_id == record["claim_id"]
        path = consumer.journal

    # A recovered live credential retries only the same claim, not a new admission.
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as successor:
        assert successor.poll() == 1
        assert json.loads(path.read_text())["claims"]["receipt"]["claim_id"] == record["claim_id"]
    assert len(effects) == 1
    assert queue.status.state == "acked"


@pytest.mark.parametrize("fails", [False, True])
def test_independent_renewal_runs_while_delivery_holds_drain_lock(runtime, monkeypatch, fails):
    store, queue = runtime
    started, renewed = threading.Event(), threading.Event()
    effects = []
    def deliver(item):
        started.set()
        assert renewed.wait(5), "renewal was blocked by the delivery mutex"
        effects.append(item.receipt.receipt_id)
    def renew_owner(**kw):
        renewed.set()
        if fails:
            raise StoreUnavailable("renewal failed")
    monkeypatch.setattr(queue, "renew_owner", renew_owner)
    with InlineCompletionConsumer(store, session_id="s", deliver=deliver) as consumer:
        register(consumer)
        original = consumer._renew_loop
        class Tick:
            first = True
            def wait(self, seconds):
                if self.first:
                    self.first = False
                    assert seconds == 60
                    assert started.wait(5)
                    return False
                return stop_holder[0].wait(seconds)
        stop_holder = []
        def accelerated_loop(credential, stop):
            stop_holder.append(stop)
            original(credential, Tick())
        monkeypatch.setattr(consumer, "_renew_loop", accelerated_loop)
        queue.admit()
        if fails:
            with pytest.raises(StoreUnavailable, match="renewal failed"):
                consumer.poll()
            assert queue.status.state == "claimed"
            assert json.loads(consumer.journal.read_text())["claims"]["receipt"]["phase"] == "delivered"
            with pytest.raises(StoreUnavailable):
                consumer.poll()
        else:
            assert consumer.poll() == 1
            assert queue.status.state == "acked"
        assert effects == ["receipt"]