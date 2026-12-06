"""The Aurora backend: one assembled backend over the control plane, one store handle per profile.

Remote verbs are typed control-plane calls; only host-local state_meta uses the explicit auxiliary coordination
file. There is no local conversation cache or generic query surface. Repositories the control plane cannot serve are present
as attributes whose every verb raises ``CapabilityUnsupported`` naming it, so a caller that reaches one fails loudly
instead of reading an empty answer or touching SQLite.
"""

from __future__ import annotations

import threading
import time
import typing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from ..core.admin import PHYSICAL_ADMIN, AdminUnsupported
from ..core.aio import AwaitableStore
from ..core.backend import PersistenceStore
from ..core.capabilities import PersistenceCapabilities
from ..core.context import ProfileScope
from ..core.errors import CapabilityUnsupported, StoreUnavailable
from ..core.health import StorageProbe, StorageState
from ._base import Context, PendingTurnLeases, UnsupportedRepository
from ._local import LocalCoordination
from ._local_registry import LOCAL_SERVED
from ._remote_registry import REMOTE_SERVED
from ._transport import AuroraTransport
from .coordination_cp.transaction import Owner

__all__ = ["CAPABILITIES", "AuroraBackend", "AuroraStorageHealth", "AuroraStore"]

CAPABILITIES = PersistenceCapabilities(
    full_text_search=True,
    substring_search=False,
    transactional_claims=True,
    cross_process=True,
    remote=True,
    reopen_durability=False,
    authority_fences=True,
    durable_admissions=True,
    receipted_writes=True,
    physical_admin=False,
)

#: Attributes of ``PersistenceStore`` that are not repositories.
_FACTS = frozenset({"scope", "read_only", "capabilities", "aio", "health"})
_SERVED: dict[str, type[UnsupportedRepository]] = dict(REMOTE_SERVED)


def _unsupported(name: str, protocol: Any, ctx: Context) -> UnsupportedRepository:
    """A repository none of whose verbs this backend serves."""
    return type(f"Unsupported_{name}", (UnsupportedRepository,), {"_name": name, "_protocol": protocol})(ctx)


_PROBE_OK_TTL_S = 15.0
_PROBE_OK_LOCK = threading.Lock()
_PROBE_OK_CACHE: dict[tuple[str, str], float] = {}


def _probe_cache_key(transport: Any, profile_name: str) -> Optional[tuple[str, str]]:
    if type(transport) is not AuroraTransport:
        return None
    client = getattr(transport, "_client", None)
    if client is not None and type(client).__name__ != "ControlPlaneClient":
        return None
    url = transport.base_url
    if not url:
        from hermes_cli.control_plane import configured_url

        from ._transport import DEFAULT_CONTROL_PLANE_URL

        url = configured_url() or DEFAULT_CONTROL_PLANE_URL
    return (url.rstrip("/"), profile_name)


def _probe_cached_ok(key: Optional[tuple[str, str]]) -> bool:
    if key is None:
        return False
    now = time.monotonic()
    with _PROBE_OK_LOCK:
        ts = _PROBE_OK_CACHE.get(key)
        return ts is not None and (now - ts) < _PROBE_OK_TTL_S


def _probe_record_ok(key: Optional[tuple[str, str]]) -> None:
    if key is None:
        return
    with _PROBE_OK_LOCK:
        _PROBE_OK_CACHE[key] = time.monotonic()


def _probe_invalidate(key: Optional[tuple[str, str]]) -> None:
    if key is None:
        return
    with _PROBE_OK_LOCK:
        _PROBE_OK_CACHE.pop(key, None)


class AuroraStorageHealth:
    """Readiness of the control plane for one profile: one ``limit=0`` listing, no row read, nothing written."""

    def __init__(self, scope: ProfileScope, transport: Optional[AuroraTransport] = None) -> None:
        self._scope = scope
        self._transport = transport or AuroraTransport()

    def storage_state(self) -> StorageState:
        return StorageState.OK

    def probe(self, *, fresh: bool = False) -> StorageProbe:
        if getattr(self._transport, "_closed", False):
            return StorageProbe("degraded", "StoreUnavailable")
        key = _probe_cache_key(self._transport, self._scope.name)
        if not fresh and _probe_cached_ok(key):
            return StorageProbe("ok", None)
        try:
            self._transport.request("GET", "/v1/sessions", query={"profile_name": self._scope.name, "limit": 0})
        except Exception as exc:  # health: allow BLE001 -- a probe reports any failure by class name, never raises
            _probe_invalidate(_probe_cache_key(self._transport, self._scope.name) or key)
            return StorageProbe("degraded", type(exc).__name__)
        _probe_record_ok(_probe_cache_key(self._transport, self._scope.name) or key)
        return StorageProbe("ok", None)


class AuroraStore:
    """One profile's remote conversations/epochs and auxiliary metadata; unported verbs refuse."""

    capabilities = CAPABILITIES

    def __init__(self, backend: AuroraBackend, scope: ProfileScope, *, read_only: bool) -> None:
        self._backend = backend
        self.scope = scope
        self.read_only = read_only
        self.executor = backend.executor
        self.health = AuroraStorageHealth(scope, backend.transport)
        self.aio = AwaitableStore(self)
        ctx = Context(backend.transport, scope, read_only, turn_leases=backend.turn_leases(scope),
                      coordination_owner=backend.coordination_owner(scope))
        for name, protocol in typing.get_type_hints(PersistenceStore).items():
            if name in _FACTS:
                continue
            if name in ("coordination", "bindings"):
                repository = LOCAL_SERVED[name](backend.local(scope), ctx)
            elif name in LOCAL_SERVED:
                repository = LOCAL_SERVED[name](backend.local(scope))
            elif name in _SERVED:
                repository = _SERVED[name](ctx)
            else:
                repository = _unsupported(name, protocol, ctx)
            setattr(self, name, repository)

    def ready(self) -> None:
        """Open eagerly: one cheap listing, raising the typed error of an unreachable or refusing control plane."""
        transport = self._backend.transport
        if getattr(self._backend, "_closed", False) or getattr(transport, "_closed", False):
            raise StoreUnavailable("aurora backend is closed")
        key = _probe_cache_key(transport, self.scope.name)
        if _probe_cached_ok(key):
            return
        try:
            transport.request("GET", "/v1/sessions", query={"profile_name": self.scope.name, "limit": 0})
        except Exception:
            _probe_invalidate(_probe_cache_key(transport, self.scope.name) or key)
            raise
        _probe_record_ok(_probe_cache_key(transport, self.scope.name) or key)

    def serves_same_store(self, other: Any) -> bool:
        return (
            isinstance(other, AuroraStore)
            and other.scope == self.scope
            and other._backend.transport.base_url == self._backend.transport.base_url
        )


class AuroraBackend:
    """Assembled over one control plane. ``stores`` is accepted for assembly symmetry, never read.

    Host-local metadata lives separately in each scope's aurora-coordination.db.
    """

    capabilities = CAPABILITIES

    def __init__(self, stores: Any = None, *, read_only: bool = False, transport: Optional[AuroraTransport] = None) -> None:
        self._read_only = read_only
        self.transport = transport or AuroraTransport()
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._closed = False
        self._locals: dict[str, LocalCoordination] = {}
        self._turn_leases: dict[str, PendingTurnLeases] = {}

    def turn_leases(self, scope: ProfileScope) -> PendingTurnLeases:
        """Per-profile tracker for pre-creation turn leases awaiting Control Plane sync."""
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            key = scope.hermes_home_key
            if key not in self._turn_leases:
                self._turn_leases[key] = PendingTurnLeases()
            return self._turn_leases[key]

    def local(self, scope: ProfileScope) -> LocalCoordination:
        """Only host-local repositories use this auxiliary store; construction touches no file."""
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            key = scope.hermes_home_key
            if key not in self._locals:
                self._locals[key] = LocalCoordination(scope.profile_dir, read_only=self._read_only)
            return self._locals[key]

    @property
    def executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aurora-aio")
            return self._executor

    def coordination_owner(self, scope: ProfileScope) -> Owner | None:
        """Bind an explicitly selected Aurora store to its existing physical install.

        The assembly selector has already chosen Aurora for this home. Derive the
        root from the target scope, never the launching process's profile. Homes
        without an install identity retain the legacy disposable-store contract;
        an existing but invalid/unreadable identity must never downgrade or mint.
        """
        from hermes_constants import get_default_hermes_root

        root = get_default_hermes_root(home=scope.profile_dir).resolve()
        try:
            (root / 'install_id').lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StoreUnavailable('Aurora coordination install identity is unavailable') from exc
        return Owner.existing(root, scope)

    def open(self, scope: ProfileScope) -> AuroraStore:
        if self._closed:
            raise StoreUnavailable("aurora backend is closed")
        return AuroraStore(self, scope, read_only=self._read_only)

    def open_store_admin(self, target: ProfileScope | Path, *, read_only: bool = True) -> AdminUnsupported:
        return AdminUnsupported(PHYSICAL_ADMIN, "aurora")

    def open_profile_repair(self, scope: ProfileScope, *, read_only: bool) -> AdminUnsupported:
        return AdminUnsupported(PHYSICAL_ADMIN, "aurora")

    def reopen(self) -> None:
        raise CapabilityUnsupported("reopen_durability")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
            locals_, self._locals = tuple(self._locals.values()), {}
        for local in locals_:
            local.close()
        self.transport.close()
        if executor is not None:
            executor.shutdown(wait=False)
