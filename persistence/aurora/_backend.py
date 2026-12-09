"""The Aurora backend: one assembled backend over the control plane, one store handle per profile.

Remote verbs are typed, physical-owner control-plane calls. There is no local
coordination file, conversation cache or generic query surface. Repositories the control plane cannot serve are present
as attributes whose every verb raises ``CapabilityUnsupported`` naming it, so a caller that reaches one fails loudly
instead of reading an empty answer or touching SQLite.
"""

from __future__ import annotations

import os
import threading
import time
import typing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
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
from .coordination_cp.assembly import PhysicalRepositories
from ._remote_registry import REMOTE_SERVED
from ._transport import AuroraTransport
from .coordination_cp.transaction import Owner
from .coordination_cp.transport import PhysicalTransport
from .coordination_cp.rollback import RollbackRepository, SCOPED_VERBS

__all__ = ["CAPABILITIES", "AuroraBackend", "AuroraStorageHealth", "AuroraStore"]

_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})


def _aurora_primary(scope: ProfileScope | None) -> bool:
    """Resolve primary selection for the requested home, not the launch profile."""
    from hermes_cli import aurora_env
    from hermes_constants import get_default_hermes_root

    sources: list[typing.Mapping[str, str]] = [os.environ]
    if scope is None:
        sources.append(aurora_env.load_aurora_env_file())
    else:
        root = get_default_hermes_root(home=scope.profile_dir)
        for home in dict.fromkeys((scope.profile_dir, root)):
            for filename in ("aurora-cp.env", ".env"):
                sources.append(aurora_env.load_profile_aurora_env(home, filename))
    for source in sources:
        if "HERMES_AURORA_PRIMARY" in source:
            return source["HERMES_AURORA_PRIMARY"].strip().lower() in aurora_env.TRUTHY
    return False


def _physical_owner_disabled(scope: ProfileScope | None = None) -> bool:
    """Return True when HERMES_AURORA_PHYSICAL_OWNER explicitly opts out of physical-owner assembly.

    Explicit ``HERMES_AURORA_PHYSICAL_OWNER=0`` must remain honored even on
    ``HERMES_AURORA_PRIMARY=1`` homes (such as ``hermes-hub``) while legacy/mixed
    sessions with NULL ``original_compression_cells`` exist; otherwise physical
    ``HydratedSessionRecords`` / ``TranscriptCut`` reads fail closed with
    ``HTTP 409 storage_unavailable``.
    """
    raw = os.environ.get("HERMES_AURORA_PHYSICAL_OWNER")  # health: allow HX002 -- temporary production rollback gate for B3 physical-owner cutover via systemd EnvironmentFile or aurora-cp.env
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in _DISABLED_VALUES
    from hermes_cli import aurora_env

    if scope is not None:
        from hermes_constants import get_default_hermes_root

        file_raw = aurora_env.first_nonempty(
            ("HERMES_AURORA_PHYSICAL_OWNER",),
            aurora_env.load_profile_aurora_env(scope.profile_dir),
            aurora_env.load_profile_aurora_env(get_default_hermes_root(home=scope.profile_dir)),
        )
    else:
        file_raw = str(aurora_env.load_aurora_env_file().get("HERMES_AURORA_PHYSICAL_OWNER") or "")
    return file_raw.strip().lower() in _DISABLED_VALUES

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
    """Read-only CP readiness; assembled stores observe their exact physical owner."""

    def __init__(self, scope: ProfileScope, transport: Optional[AuroraTransport] = None,
                 *, context: Context | None = None) -> None:
        self._scope = scope
        self._transport = transport or AuroraTransport()
        self._context = context

    def storage_state(self) -> StorageState:
        return StorageState.OK

    def probe(self, *, fresh: bool = False) -> StorageProbe:
        if getattr(self._transport, "_closed", False):
            return StorageProbe("degraded", "StoreUnavailable")
        owner = self._context.coordination_owner if self._context else None
        identity = owner.install_id + ':' + self._scope.hermes_home_key if owner else self._scope.name
        key = _probe_cache_key(self._transport, identity)
        if not fresh and _probe_cached_ok(key):
            return StorageProbe("ok", None)
        try:
            self.ready_observation()
        except Exception as exc:  # health: allow BLE001 -- a probe reports any failure by class name, never raises
            _probe_invalidate(key)
            return StorageProbe("degraded", type(exc).__name__)
        _probe_record_ok(key)
        return StorageProbe("ok", None)

    def ready_observation(self) -> None:
        if self._context is not None:
            from ._runtime_physical import observation

            observation(self._context)
        else:
            self._transport.request("GET", "/v1/sessions", query={"profile_name": self._scope.name, "limit": 0})


class AuroraStore:
    """One physical home's CP repositories; unported label routes refuse."""

    capabilities = CAPABILITIES

    def __init__(self, backend: AuroraBackend, scope: ProfileScope, *, read_only: bool,
                 force_physical: bool = False) -> None:
        self._backend = backend
        self.scope = scope
        self.read_only = read_only
        self.executor = backend.executor
        self.aio = AwaitableStore(self)
        if not force_physical and _physical_owner_disabled(scope):
            self._owner: Owner | None = None
            ctx = Context(
                backend.transport,
                scope,
                read_only,
                turn_leases=backend.turn_leases(scope),
                coordination_owner=None,
            )
            self.health = AuroraStorageHealth(scope, backend.transport, context=None)
            # Rollback controls execution/coordination assembly, not permission
            # to list or mutate another physical home's sessions by label.
            owner = backend.existing_owner(scope)
            sessions_ctx = ctx if owner is None else replace(
                ctx, transport=PhysicalTransport(backend.transport, owner), coordination_owner=owner,
            )
            for name, protocol in typing.get_type_hints(PersistenceStore).items():
                if name in _FACTS:
                    continue
                if name in ("coordination", "bindings"):
                    repository = LOCAL_SERVED[name](backend.local(scope), ctx)
                elif name in LOCAL_SERVED:
                    repository = LOCAL_SERVED[name](backend.local(scope))
                elif name in _SERVED:
                    repository = _SERVED[name](ctx)
                    if owner is not None and name in SCOPED_VERBS:
                        repository = RollbackRepository(repository, _SERVED[name](sessions_ctx), SCOPED_VERBS[name])
                else:
                    repository = _unsupported(name, protocol, ctx)
                setattr(self, name, repository)
            return

        physical = backend.physical(scope)
        self._owner = physical.owner
        ctx, repositories = physical.bind(scope, relational_receipts=_aurora_primary(scope))
        self.health = AuroraStorageHealth(scope, backend.transport, context=ctx)

        for name, protocol in typing.get_type_hints(PersistenceStore).items():
            if name in _FACTS:
                continue
            if name in repositories:
                repository = repositories[name]
            elif name in _SERVED and name not in {"usage", "usage_analytics", "search"}:
                repository = _SERVED[name](ctx)
            else:
                repository = _unsupported(name, protocol, ctx)
            setattr(self, name, repository)

    def ready(self) -> None:
        """Observe the physical owner without provisioning or allocating an epoch."""
        transport = self._backend.transport
        if getattr(self._backend, "_closed", False) or getattr(transport, "_closed", False):
            raise StoreUnavailable("aurora backend is closed")
        identity = (
            self._owner.install_id + ':' + self.scope.hermes_home_key
            if self._owner is not None
            else self.scope.name
        )
        key = _probe_cache_key(transport, identity)
        if _probe_cached_ok(key):
            return
        try:
            self.health.ready_observation()
        except Exception:
            _probe_invalidate(key)
            raise
        _probe_record_ok(key)

    def serves_same_store(self, other: Any) -> bool:
        return (
            isinstance(other, AuroraStore)
            and other.scope == self.scope
            and other._owner == self._owner
            and other._backend.transport.base_url == self._backend.transport.base_url
        )


class AuroraBackend:
    """One control plane with immutable physical-home ownership, never local SQLite.

    ``stores`` is accepted for assembly symmetry, never read.
    """

    capabilities = CAPABILITIES

    def __init__(self, stores: Any = None, *, read_only: bool = False, transport: Optional[AuroraTransport] = None) -> None:
        self._read_only = read_only
        self.transport = transport or AuroraTransport()
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._closed = False
        self._locals: dict[str, LocalCoordination] = {}
        self._physical: dict[str, PhysicalRepositories] = {}
        self._turn_leases: dict[str, PendingTurnLeases] = {}

    def local(self, scope: ProfileScope) -> LocalCoordination:
        """Only host-local repositories use this auxiliary store; construction touches no file."""
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            key = scope.hermes_home_key
            if key not in self._locals:
                self._locals[key] = LocalCoordination(scope.profile_dir, read_only=self._read_only)
            return self._locals[key]

    def turn_leases(self, scope: ProfileScope) -> PendingTurnLeases:
        """Per-profile tracker for pre-creation turn leases awaiting Control Plane sync."""
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            key = scope.hermes_home_key
            if key not in self._turn_leases:
                self._turn_leases[key] = PendingTurnLeases()
            return self._turn_leases[key]

    def physical(self, scope: ProfileScope) -> PhysicalRepositories:
        """Bind an existing physical owner without provisioning or allocating an epoch."""
        leases = self.turn_leases(scope)
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora backend is closed")
            key = scope.hermes_home_key
            if key not in self._physical:
                self._physical[key] = PhysicalRepositories(
                    self.transport, scope, read_only=self._read_only, turn_leases=leases,
                )
            return self._physical[key]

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
        if _physical_owner_disabled(scope):
            return None
        return self.existing_owner(scope)

    def existing_owner(self, scope: ProfileScope) -> Owner | None:
        """Read retained home identity independently of execution rollout; never mint."""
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

    def open_physical(self, scope: ProfileScope) -> AuroraStore:
        """Explicit existing-owner handle beside, never instead of, the rollback default.

        Construction neither provisions an identity nor observes/allocates an epoch.
        The caller must bind its selected sessions and actual epoch separately.
        Lifetime belongs to this backend, like ordinary handles and physical repositories.
        """
        if self._closed:
            raise StoreUnavailable("aurora backend is closed")
        return AuroraStore(self, scope, read_only=self._read_only, force_physical=True)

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
            physical, self._physical = tuple(self._physical.values()), {}
        for local in locals_:
            local.close()
        for repositories in physical:
            repositories.close()
        self.transport.close()
        if executor is not None:
            executor.shutdown(wait=False)