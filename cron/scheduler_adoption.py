"""Restart-safe worker adoption; remote CAS outcomes are never replayed automatically."""
from __future__ import annotations


class WorkerNeverAdoptedError(RuntimeError):
    """The worker exited while the durable row still held the gateway's pending handoff."""


def raise_if_never_adopted(record, returncode, stderr_tail: str) -> None:
    """Hand a dead worker's failure back to the dispatcher when it never adopted the row.

    Retrying adoption can outlast the gateway's acknowledgement window, so elapsed time
    cannot tell a run that never started from one whose owner died mid-run. The ledger can:
    adoption is the single ``claimed`` -> ``running`` CAS, and an exited process can no longer
    win it. A row still ``claimed`` with its handoff pending ran nothing, is still owned by
    the gateway, and must leave through the dispatch-failure lane that notifies the owner.
    """
    if record and record.get("status") == "claimed" and record.get("handoff_pending"):
        raise WorkerNeverAdoptedError(
            f"cron external worker exited before ownership acknowledgement "
            f"(exit {returncode}){stderr_tail}")
