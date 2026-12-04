"""Explicit inline runtime consumer for the CP's durable completion queue.

The callback receives a structured completion, never human input. Return only after
its receipt-keyed effect is durable. A crash during the callback is uncertain and
is NOT reexecuted automatically. Gateway-owned sessions use their normal admission
executor instead; constructing this consumer never adopts a gateway session.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable
from uuid import uuid4

from agent.memory_provider import spawn_context_thread
from agent.runtime_scope import bind_profile_scope
from hermes_cli.active_sessions import _FileLock
from persistence.authority.completions import ClaimedCompletion, OwnerCredential
from persistence.core.backend import PersistenceStore
from persistence.core.errors import PersistenceError
from utils.files import atomic_json_write

__all__ = ["InlineCompletionConsumer", "UncertainCompletion"]


class UncertainCompletion(RuntimeError):
    """An execution may have started; its receipt needs explicit reconciliation."""


class InlineCompletionConsumer:
    """A single real inline runtime, explicitly registered while its drain is running.

    Use as a context manager, then register with fresh revision/generation fences,
    then run(stop). The private journal is custody, not admission authority. A second
    process cannot use it while this consumer lives. Reconnect uses saved credentials
    and claim IDs; the CP rechecks incarnation/generation on every operation. A new
    physical compression session requires explicit register with fresh fences. Reset
    must use a new consumer/journal. No registrations or threads start in __init__.
    """

    def __init__(self, store: PersistenceStore, *, session_id: str,
                 deliver: Callable[[ClaimedCompletion], None], journal: Path | None = None):
        self.store = store
        self.session_id = session_id
        self.deliver = deliver
        key = hashlib.sha256(session_id.encode()).hexdigest()
        self.journal = journal or store.scope.profile_dir / "runtime" / "producer-completions" / f"{key}.json"
        self._lock = _FileLock(self.journal.with_suffix(".lock"), timeout=0)
        self._mutex = threading.RLock()
        self._state: dict = {}
        self._entered = False
        self._renew_at = 0.0
        self._renewal_error: PersistenceError | None = None

    def __enter__(self):
        self._lock.__enter__()
        try:
            try:
                self._state = json.loads(self.journal.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                self._state = {"profile_name": self.store.scope.name, "runtime_id": str(uuid4()),
                               "credential": None, "claims": {}}
            if self._state["profile_name"] != self.store.scope.name:
                raise ValueError("completion journal belongs to another profile")
            self._entered = True
            self._save()
            return self
        except BaseException:
            self._lock.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb):
        # Keep the durable credential for reconnect. Explicit close releases ownership;
        # process death merely lets the server's TTL expire, never starts a replacement.
        self._entered = False
        self._lock.__exit__(exc_type, exc, tb)

    def _save(self) -> None:
        atomic_json_write(self.journal, self._state, mode=0o600, fsync_dir=True)

    def _credential(self) -> OwnerCredential:
        if not self._entered:
            raise RuntimeError("completion consumer is not entered")
        data = self._state.get("credential")
        if data is None:
            raise RuntimeError("completion consumer is not registered")
        return OwnerCredential(**data)

    def register(self, *, expected_revision: int, expected_generation: int,
                 expected_incarnation: str | None) -> None:
        """CAS registration. Never derives permission from a local lease/epoch."""
        with self._mutex:
            if not self._entered:
                raise RuntimeError("completion consumer is not entered")
            saved = self._state.get("credential")
            registered = self.store.completions.register_owner(
                session_id=self.session_id, runtime_id=self._state["runtime_id"],
                expected_revision=expected_revision, expected_generation=expected_generation,
                expected_incarnation=expected_incarnation,
                owner_token=saved["owner_token"] if saved else None)
            self._state["credential"] = asdict(OwnerCredential(
                self.session_id, self._state["runtime_id"], registered.owner.incarnation,
                registered.owner_token))
            self._save()
            self._renew_at = time.monotonic() + 60
            self._renewal_error = None

    def renew(self) -> None:
        with self._mutex:
            self.store.completions.renew_owner(credential=self._credential())
            self._renew_at = time.monotonic() + 60

    def close(self) -> None:
        """Explicit owner shutdown, leaving uncertain claims as immutable receipts."""
        with self._mutex:
            self.store.completions.release_owner(credential=self._credential())
            self._state["credential"] = None
            self._save()

    def poll(self) -> int:
        """Recover durable wake queue, execute each fresh claim at most once locally.

        A lost ACK retries ACK only. A failed/uncertain callback leaves executing
        state and raises UncertainCompletion on recovery, never a second effect.
        """
        with self._mutex:
            credential = self._credential()
            self._check_renewal()
            if credential.session_id != self.session_id:
                raise RuntimeError("physical session changed; register with fresh fences")
            if time.monotonic() >= self._renew_at:
                self.renew()
            count = 0
            with self._keep_alive(credential):
                for status in self.store.completions.pending(credential=credential):
                    self._check_renewal()
                    if self._consume(status, credential):
                        count += 1
            return count

    def _check_renewal(self) -> None:
        if self._renewal_error is not None:
            raise self._renewal_error

    @contextmanager
    def _keep_alive(self, credential: OwnerCredential):
        # The drain mutex serializes register/close/poll, but must not stop renewal
        # during a slow callback or queue batch. Use its immutable credential here.
        stop = threading.Event()
        thread = spawn_context_thread(target=self._renew_loop, args=(credential, stop),
                                  name="inline-completion-renew", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
        self._check_renewal()

    def _renew_loop(self, credential: OwnerCredential, stop: threading.Event) -> None:
        while not stop.wait(60):
            try:
                self.store.completions.renew_owner(credential=credential)
            except PersistenceError as exc:
                self._renewal_error = exc
                return

    def _consume(self, status, credential: OwnerCredential) -> bool:
        receipt = status.receipt
        claims = self._state["claims"]
        record = claims.get(receipt.receipt_id)
        if record is None:
            if status.state != "queued":
                raise UncertainCompletion(receipt.receipt_id)
            record = {"claim_id": str(uuid4()), "phase": "claiming"}
            claims[receipt.receipt_id] = record
        if record["phase"] == "executing":
            raise UncertainCompletion(receipt.receipt_id)
        if record["phase"] == "acked":
            return False
        if record["phase"] == "claiming":
            # A previous save may have failed with the record still in memory.
            # Every claim attempt needs durable identity before a lost response.
            self._save()
            claimed = self.store.completions.claim(credential=credential,
                producer_id=receipt.producer_id, claim_id=record["claim_id"])
            if claimed.state == "acked":
                record["phase"] = "acked"
                self._save()
                return False
            if not isinstance(claimed, ClaimedCompletion):
                raise UncertainCompletion(receipt.receipt_id)
            # A delayed claim response can outlive a known ownership refusal.
            # Preserve claiming custody so recovery can retry the same claim only.
            self._check_renewal()
            record["phase"] = "executing"
            self._save()  # crash from here through callback return is uncertain
            with bind_profile_scope(self.store.scope.profile_dir):
                # Journal fsync may have blocked while renewal refused ownership.
                self._check_renewal()
                self.deliver(claimed)
            record["phase"] = "delivered"
            self._save()
        self._check_renewal()
        self.store.completions.ack(credential=credential,
            producer_id=receipt.producer_id, claim_id=record["claim_id"])
        record["phase"] = "acked"
        self._save()
        return True

    def run(self, stop: threading.Event, *, poll_seconds: float = 1.0) -> None:
        """Run the actual consumer until shutdown; durable polling recovers missed wakes.

        Transport/fence errors propagate to the runtime supervisor. Nothing silently
        re-registers, reclaims, or reexecutes uncertain work. Call close on clean exit.
        """
        if not 0 < poll_seconds <= 60:
            raise ValueError("poll_seconds must be in (0, 60]")
        self._credential()
        while not stop.is_set():
            self.poll()
            stop.wait(poll_seconds)