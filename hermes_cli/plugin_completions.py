"""Replayable routed producer completions, separate from inline completion consumers.

Call synchronously OFF the event loop. The gateway owns routing, provenance and
admission; callers supply only a stable producer key and immutable text. A timeout
is uncertain: retry/read the SAME key and text, never invent another identity.
No viewer is registered and no execution authority is granted by this API.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from hermes_cli.config_backend import ConfigBackendUnavailable
from persistence.core.errors import AuthorityRefusal, CapabilityUnsupported, PersistenceError, StoreUnavailable, TransientStoreError
from persistence_assembly import open_persistence_reader

__all__ = ["RoutedCompletionReceipt", "RoutedCompletionRefusal",
           "admit_routed_completion", "read_routed_completion"]


@dataclass(frozen=True)
class RoutedCompletionReceipt:
    """Committed FIFO receipt, or qualified absence of the addressed session.

    ``admitted`` proves durable admission, not execution or outbound delivery.
    ``session_id`` is the ledger owner (including local creation-route aliases).
    """
    status: Literal['admitted', 'missing']
    session_id: str
    admission_id: str | None


class RoutedCompletionRefusal(RuntimeError):
    """Bounded code and retry class; never embeds store/connector exception text.

    ``transient`` may clear by retrying unchanged input; ``blocked`` requires a
    route/policy/capability change. Neither means the completion was not committed.
    """
    def __init__(self, reason: str, *, kind: Literal['transient', 'blocked'] = 'blocked'):
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


_TRANSIENT = frozenset({'runtime_draining', 'runtime_retired', 'stale_epoch', 'stale_generation',
                        'storage_unavailable', 'queue_full', 'revision_conflict', 'admission_started',
                        'unknown_execution'})
_STORE_CODES = _TRANSIENT | frozenset({'admission_conflict', 'invalid_params', 'not_found',
    'ownership_conflict', 'permission_denied', 'profile_mismatch', 'runtime_coordination_required',
    'session_busy', 'session_idle', 'producer_not_started', 'worker_not_live', 'unsupported_producer'})


def _refusal(exc: Exception) -> RoutedCompletionRefusal:
    if isinstance(exc, AuthorityRefusal):
        return RoutedCompletionRefusal('store_' + exc.reason if exc.reason in _STORE_CODES else 'store_refused',
            kind='transient' if exc.reason in _TRANSIENT else 'blocked')
    if isinstance(exc, CapabilityUnsupported):
        return RoutedCompletionRefusal('capability_unsupported')
    return RoutedCompletionRefusal('storage_unavailable',
        kind='transient' if isinstance(exc, (TransientStoreError, StoreUnavailable, OSError)) else 'blocked')


def _validate(home, session_id, producer_id, text):
    if (not isinstance(home, Path) or not home.is_absolute()
            or any(not isinstance(value, str) or not value.strip() or '\x00' in value
                   for value in (session_id, producer_id, text))):
        raise RoutedCompletionRefusal('invalid_payload')
    return home.resolve()


def _check_home(store, home):
    if store.scope.profile_dir.resolve() != home:
        raise RoutedCompletionRefusal('foreign_profile')


def _require_off_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RoutedCompletionRefusal('off_loop_required')


def _read(store, session_id, producer_id, text):
    if store.sessions.get(session_id) is None:
        return RoutedCompletionReceipt('missing', session_id, None)
    root = (store.lineage.lineage(session_id) or (session_id,))[0]
    owner = store.bindings.lineage_owner(root)
    # Compression and local /new segments keep admissions on a logical/creation
    # owner. A route change must not hide an already committed receipt.
    for candidate in dict.fromkeys((root, owner)):
        for row in store.admissions.list(session_id=candidate, pending_only=False):
            if row.request_id == producer_id and row.principal_id.startswith('automation:'):
                if row.payload.get('text') != text:
                    raise RoutedCompletionRefusal('admission_payload_mismatch')
                return RoutedCompletionReceipt('admitted', candidate, row.admission_id)
    return None


def read_routed_completion(*, home: Path, session_id: str, producer_id: str,
                           text: str) -> RoutedCompletionReceipt | None:
    """Read the actual profile store without requiring a live gateway.

    None proves no committed admission of this producer on this conversation;
    ``missing`` proves the addressed session is absent. Errors never become either.
    Receipt lookup follows ledger aliases even after the route moved or disconnected.
    This is read-only: unadopted inline history remains unadopted.
    """
    home = _validate(home, session_id, producer_id, text)
    _require_off_loop()
    try:
        with open_persistence_reader(home) as store:
            _check_home(store, home)
            return _read(store, session_id, producer_id, text)
    except RoutedCompletionRefusal:
        raise
    except ConfigBackendUnavailable:
        raise RoutedCompletionRefusal('configuration_unavailable', kind='transient') from None
    except (PersistenceError, OSError, ValueError, RuntimeError) as exc:
        raise _refusal(exc) from None


def _runtime(home):
    from hermes_cli import plugins
    from gateway.session_authorities import authority_for_home
    published = plugins._published_gateway_message_injector
    if published is None:
        raise RoutedCompletionRefusal('gateway_unavailable', kind='transient')
    runner: Any = published[0]
    loop = getattr(runner, '_gateway_loop', None)
    if loop is None or not loop.is_running() or not runner._running:
        raise RoutedCompletionRefusal('gateway_unavailable', kind='transient')
    authority = authority_for_home(runner, home)
    if authority is None:
        raise RoutedCompletionRefusal('profile_owner_unavailable', kind='transient')
    _check_home(authority.persistence, home)
    return runner, authority, loop


def _recorded_route(store, sid):
    for candidate in dict.fromkeys((store.lineage.tip(sid), sid)):
        row = store.sessions.get(candidate)
        if row is not None and row.session_key:
            return row.session_key
    return None


def _resolve(runner, authority, sid):
    from gateway.config import Platform
    from gateway.session_detached import detached_route_of, route_entry
    from gateway.session_local_recovery import restore_local_session
    store = authority.persistence
    live = authority.sessions.get(sid)
    local_owner = store.bindings.lineage_owner(sid)
    if live is None and store.bindings.binding_marks(local_owner).policy:
        restore_local_session(authority, local_owner)
        live = authority.sessions[local_owner]
    route = live.route if live is not None and live.route else _recorded_route(store, sid)
    if not route:
        raise RoutedCompletionRefusal('unsupported_surface')
    entry = route_entry(authority, route)
    if entry is None or entry.origin is None:
        raise RoutedCompletionRefusal('route_not_found')
    if entry.suspended:
        raise RoutedCompletionRefusal('route_suspended')
    if store.bindings.lineage_owner(authority.logical_owner(entry.session_id)) != local_owner:
        raise RoutedCompletionRefusal('route_moved')
    if live is not None and detached_route_of(live.source):
        return entry, live.source
    if entry.origin.platform == Platform.LOCAL:
        owner = entry.origin.chat_id
        restore_local_session(authority, owner)
        live = authority.sessions[owner]
        if live.route != route:
            raise RoutedCompletionRefusal('route_moved')
        return entry, live.source
    if entry.origin.platform == Platform.API_SERVER:
        raise RoutedCompletionRefusal('unsupported_surface')
    from gateway.session_automation import committed_route_envelope
    from gateway.session_envelope import restore_native_source
    envelope = committed_route_envelope(authority, entry)
    if envelope is None:
        raise RoutedCompletionRefusal('no_committed_turn')
    # Borrow only the canonical source/provenance, never old attachments or
    # event context. The source-only codec deliberately performs no media I/O.
    source = restore_native_source({'native_text_v1': envelope}, runner)
    return entry, source


async def _admit_in_owner_scope(runner, authority, home, session_id, producer_id, text):
    from gateway.session_authorities import async_owner_scope, require_serving
    from gateway.session_authority import keyed_turn
    async with async_owner_scope(authority):
        require_serving(authority)
        _check_home(authority.persistence, home)
        root = await asyncio.to_thread(authority.logical_owner, session_id)
        owner = await asyncio.to_thread(authority.persistence.bindings.lineage_owner, root)
        # Store replay keys include the route principal. A native -> detached
        # move can change it while a write is awaiting its worker. Serialize the
        # read/admit/read cut by stable creation owner, not by mutable route or
        # physical compression tip. Reuse the owner's bounded FIFO lock table;
        # it removes entries after the last waiter and is not another ledger.
        async with keyed_turn(authority._route_turns, ('routed-completion', owner)):
            return await _admit_on_route(runner, authority, home, session_id, producer_id, text)


async def _admit_on_route(runner, authority, home, session_id, producer_id, text):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session_detached import detached_route_of
    existing = await asyncio.to_thread(_read, authority.persistence, session_id, producer_id, text)
    if existing is not None:
        return existing
    sid = await asyncio.to_thread(authority.logical_owner, session_id)
    entry, source = _resolve(runner, authority, sid)
    # No source/profile inference at the plugin boundary: current core routing
    # policy decides the route's profile exactly as for other plugin ingress.
    if not runner._plugin_messaging_session_owned(entry.session_key, plugin_home=home,
                                                 plugin_id='routed-completion'):
        raise RoutedCompletionRefusal('foreign_profile')
    adapter = runner._adapter_for_source(source)
    if adapter is None:
        raise RoutedCompletionRefusal('adapter_unavailable')
    if source.platform != Platform.LOCAL and not detached_route_of(source):
        if not runner._is_user_authorized_for_source(source, allow_adapter_delegation=False):
            raise RoutedCompletionRefusal('unauthorized')
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, internal=True,
        allow_gateway_control=False, message_id=producer_id,
        metadata={'gateway_session_key': entry.session_key, 'gateway_session_id': entry.session_id})
    await authority.admit_automation(adapter, event, producer_id)
    observed = await asyncio.to_thread(_read, authority.persistence, session_id, producer_id, text)
    if observed is None or observed.status != 'admitted':
        raise RoutedCompletionRefusal('admission_not_committed', kind='transient')
    return observed


async def _admit(runner, authority, home, session_id, producer_id, text):
    from gateway.session_runtime_workers import track_mutation
    # Cancellation of the observing Future must not release the cross-route
    # replay lock while its shielded physical admission can still commit.
    operation = track_mutation(authority,
        _admit_contained(runner, authority, home, session_id, producer_id, text))
    return await asyncio.shield(operation)


async def _admit_contained(runner, authority, home, session_id, producer_id, text):
    try:
        return await _admit_in_owner_scope(runner, authority, home, session_id, producer_id, text)
    except ConfigBackendUnavailable:
        # SystemExit must be contained on the owner loop, not at Future.result:
        # otherwise asyncio treats the configuration outage as process shutdown.
        raise RoutedCompletionRefusal('configuration_unavailable', kind='transient') from None


def admit_routed_completion(*, home: Path, session_id: str, producer_id: str, text: str,
                            timeout: float = 20.0) -> RoutedCompletionReceipt:
    """Commit/replay unchanged producer input through the owning gateway FIFO.

    Synchronous off-loop only. No gateway is launched, session adopted or viewer
    attached. Missing is returned only after an actual qualified store read. The
    wait timeout does NOT cancel admission: read/retry the same identity and text.
    An existing receipt is read back even without a live owner or current route.
    """
    home = _validate(home, session_id, producer_id, text)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise RoutedCompletionRefusal('invalid_timeout')
    _require_off_loop()
    existing = read_routed_completion(home=home, session_id=session_id, producer_id=producer_id, text=text)
    if existing is not None:
        return existing
    try:
        runner, authority, loop = _runtime(home)
        from hermes_cli.plugin_cards import _schedule
        future = _schedule(runner, loop, _admit(runner, authority, home, session_id, producer_id, text))
        if future is None:
            raise RoutedCompletionRefusal('gateway_unavailable', kind='transient')
        return future.result(timeout)
    except concurrent.futures.TimeoutError:
        raise RoutedCompletionRefusal('admission_timeout', kind='transient') from None
    except concurrent.futures.CancelledError:
        raise RoutedCompletionRefusal('admission_cancelled', kind='transient') from None
    except RoutedCompletionRefusal:
        raise
    except (PersistenceError, OSError, ValueError, RuntimeError) as exc:
        raise _refusal(exc) from None
