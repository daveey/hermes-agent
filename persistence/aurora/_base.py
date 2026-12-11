"""Shared plumbing of the Aurora repositories: the per-store context and the explicit refusal of every unsupported verb."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Callable, NoReturn, Optional

from ..core.context import ProfileScope
from ..core.errors import CapabilityUnsupported, PermanentStoreError
from ._transport import AuroraTransport, quote
from .coordination_cp.transaction import Owner
from .coordination_cp.usage_order import UsageOrder

__all__ = ["Context", "PendingTurnLeases", "UnsupportedRepository", "refuse"]


class PendingTurnLeases:
    """Thread-safe tracker for pre-creation turn leases acquired before the session row exists on CP."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, float]] = {}

    def mark_pending(self, session_id: str, holder: str, ttl_seconds: float) -> None:
        with self._lock:
            self._pending[session_id] = (holder, max(0.1, float(ttl_seconds)))

    def get_pending(self, session_id: str) -> Optional[tuple[str, float]]:
        with self._lock:
            return self._pending.get(session_id)

    def is_pending(self, session_id: str, holder: str) -> bool:
        with self._lock:
            entry = self._pending.get(session_id)
            return entry is not None and entry[0] == holder

    def clear_pending(self, session_id: str, holder: Optional[str] = None) -> bool:
        with self._lock:
            entry = self._pending.get(session_id)
            if entry is None:
                return False
            if holder is not None and entry[0] != holder:
                return False
            del self._pending[session_id]
            return True


@dataclass(frozen=True, slots=True)
class Context:
    """What every repository of one store handle acts through: the transport, the one profile it is bound to and
    whether the handle may write. ``profile`` is sent on every request so no verb ever reads or writes another profile."""

    transport: AuroraTransport
    scope: ProfileScope
    read_only: bool
    turn_leases: PendingTurnLeases = field(default_factory=PendingTurnLeases, compare=False, repr=False)
    coordination_owner: Owner | None = None
    runtime_scope: Owner | None = None
    relational_receipts: bool = False
    usage_order: UsageOrder | None = field(default=None, compare=False, repr=False)
    rollback_owner: Owner | None = None

    def flush_usage_for_read(self, *, skip_running_loop: bool = False) -> bool:
        """Finite exact-reader barrier on this physical holder, never a replay."""
        if self.usage_order is None:
            return True
        if skip_running_loop:
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                return self.usage_order.flush(0.)
        return self.usage_order.flush(5.)

    def __post_init__(self) -> None:
        if self.runtime_scope is not None:
            if self.runtime_scope.profile_home != str(self.scope.profile_dir):
                raise PermanentStoreError('Runtime scope does not match the bound profile home')
            if self.coordination_owner is not None:
                raise PermanentStoreError('Typed runtime scope and physical owner are mutually exclusive')
        if self.coordination_owner is not None and self.coordination_owner.profile_home != str(self.scope.profile_dir):
            raise PermanentStoreError('Physical runtime owner does not match the bound profile home')
        if self.rollback_owner is not None and self.rollback_owner.profile_home != str(self.scope.profile_dir):
            raise PermanentStoreError('Physical runtime owner does not match the bound profile home')

    def runtime_fields(self) -> dict[str, Any]:
        if self.coordination_owner is not None:
            return {'physical_owner': self.coordination_owner.wire()}
        return self.runtime_scope.wire() if self.runtime_scope is not None else {}

    def rollback_owner_fields(self) -> dict[str, str]:
        if self.coordination_owner is not None or self.rollback_owner is None:
            return {}
        return self.rollback_owner.wire()

    @property
    def profile(self) -> str:
        return self.scope.name

    def require_writable(self) -> None:
        if self.read_only:
            raise PermanentStoreError("aurora store handle is read-only")

    def sync_pending_turn_lease(
        self,
        session_id: str,
        *,
        holder: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
    ) -> bool:
        """If ``session_id`` has a pre-creation turn lease awaiting CP sync, acquire it on CP now."""
        if self.coordination_owner is not None:
            return False
        sid = str(session_id)
        pending = self.turn_leases.get_pending(sid)
        if pending is None:
            return False
        pending_holder, pending_ttl = pending
        if holder is not None and pending_holder != holder:
            return False
        effective_ttl = max(0.1, float(ttl_seconds if ttl_seconds is not None else pending_ttl))
        out = self.transport.request(
            "POST",
            f"/v1/sessions/{quote(sid)}/turn-lease",
            body={"holder": pending_holder, "ttl_seconds": effective_ttl},
            entity="session",
            entity_id=sid,
        )
        if out is None:
            return False
        self.turn_leases.clear_pending(sid, pending_holder)
        return bool(out.get("acquired"))


def refuse(what: str) -> NoReturn:
    """The explicit answer to a verb the Aurora backend does not serve: never an empty result, never a local fallback."""
    raise CapabilityUnsupported(f"aurora:{what}")


class UnsupportedRepository:
    """A repository none of whose verbs the Aurora backend serves, or a base whose unimplemented verbs refuse.

    Every public verb the repository's protocol declares is callable and raises ``CapabilityUnsupported`` naming it
    (so ``store.aio`` and ``isinstance`` against the protocol keep working); any other name is an ``AttributeError``.
    """

    _name = ""
    _protocol: Any = None

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    def __getattr__(self, name: str) -> Callable[..., NoReturn]:
        if name.startswith("_") or self._protocol is None or not callable(getattr(self._protocol, name, None)):
            raise AttributeError(name)

        def unsupported(*args: Any, **kwargs: Any) -> NoReturn:
            refuse(f"{self._name}.{name}")

        unsupported.__name__ = name
        return unsupported
