"""Completion custody across journal I/O failures and concurrent owner refusal."""
import json
import threading
from types import SimpleNamespace

import pytest

from hermes_cli.producer_completions import InlineCompletionConsumer, UncertainCompletion
from persistence import AuthorityRefusal, ProfileScope, StoreUnavailable
from tests.hermes_cli.test_producer_completions import Queue, register


@pytest.mark.parametrize("lose_ownership", [False, True])
def test_refusal_during_executing_journal_fsync_prevents_callback(tmp_path, monkeypatch, lose_ownership):
    queue = Queue()
    store = SimpleNamespace(scope=ProfileScope(tmp_path, "work"), completions=queue)
    effects = []
    saving, renewal_done = threading.Event(), threading.Event()
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)
        original_save = consumer._save
        original_loop = consumer._renew_loop
        stop_holder = []

        def save():
            if any(record["phase"] == "executing" for record in consumer._state["claims"].values()):
                saving.set()
                assert renewal_done.wait(5)
            original_save()

        class Tick:
            first = True
            def wait(self, seconds):
                if self.first:
                    self.first = False
                    assert saving.wait(5)
                    return False
                renewal_done.set()
                return stop_holder[0].wait(seconds)

        def renew(**kwargs):
            if lose_ownership:
                raise AuthorityRefusal("inline_owner_missing_or_expired")

        def accelerated_loop(credential, stop):
            stop_holder.append(stop)
            try:
                original_loop(credential, Tick())
            finally:
                renewal_done.set()

        monkeypatch.setattr(queue, "renew_owner", renew)
        monkeypatch.setattr(consumer, "_renew_loop", accelerated_loop)
        monkeypatch.setattr(consumer, "_save", save)
        queue.admit()
        if lose_ownership:
            with pytest.raises(AuthorityRefusal, match="inline_owner_missing_or_expired"):
                consumer.poll()
            assert effects == [], "callback started after known ownership refusal during journal I/O"
        else:
            assert consumer.poll() == 1
            assert len(effects) == 1
    if lose_ownership:
        # The executing marker stays conservative even when entry was refused:
        # a successor must not infer that an external effect is safe to retry.
        saved = json.loads(consumer.journal.read_text())["claims"]["receipt"]
        assert saved["phase"] == "executing"
        monkeypatch.setattr(queue, "renew_owner", lambda **kwargs: None)
        with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as successor:
            with pytest.raises(UncertainCompletion, match="receipt"):
                successor.poll()
        assert effects == []
        assert queue.status.state == "claimed"


def test_retry_after_failed_claim_journal_save_never_claims_without_durable_identity(tmp_path, monkeypatch):
    queue = Queue()
    store = SimpleNamespace(scope=ProfileScope(tmp_path, "work"), completions=queue)
    effects = []
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)
        queue.admit()
        original_save = consumer._save
        original_claim = queue.claim
        failed = False
        durable_at_claim = []

        def fail_once():
            nonlocal failed
            if not failed and consumer._state["claims"]:
                failed = True
                raise OSError("injected pre-rename journal write failure")
            original_save()

        def inspect_claim(**kwargs):
            saved = json.loads(consumer.journal.read_text())["claims"].get("receipt")
            durable_at_claim.append(saved is not None and saved["claim_id"] == kwargs["claim_id"])
            return original_claim(**kwargs)

        monkeypatch.setattr(consumer, "_save", fail_once)
        monkeypatch.setattr(queue, "claim", inspect_claim)
        with pytest.raises(OSError, match="journal write failure"):
            consumer.poll()
        assert not effects and queue.status.state == "queued"
        consumer.poll()
        assert durable_at_claim == [True], "same-process retry bypassed failed durable claim write"
        assert len(effects) == 1


def test_failed_claim_journal_save_then_lost_claim_reply_is_recoverable(tmp_path, monkeypatch):
    queue = Queue()
    store = SimpleNamespace(scope=ProfileScope(tmp_path, "work"), completions=queue)
    effects = []
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as consumer:
        register(consumer)
        queue.admit()
        original_save = consumer._save
        failed = False

        def fail_once():
            nonlocal failed
            if not failed and consumer._state["claims"]:
                failed = True
                raise OSError("injected pre-rename journal write failure")
            original_save()

        monkeypatch.setattr(consumer, "_save", fail_once)
        with pytest.raises(OSError):
            consumer.poll()
        queue.fail_claim = True
        with pytest.raises(StoreUnavailable, match="lost claim reply"):
            consumer.poll()
        assert effects == []
        claim_id = queue.status.claim_id
    with InlineCompletionConsumer(store, session_id="s", deliver=effects.append) as successor:
        assert successor.poll() == 1
    assert queue.status.claim_id == claim_id
    assert len(effects) == 1
