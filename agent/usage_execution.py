"""Adopted execution accounting at provider callback boundaries. [daveey]

No producer activation lives here. A protocol2 bootstrap is issued only after the
owner's persistent compatibility fences are installed. Until adapter coverage is
proved, every callback is opaque: raw known fields are lower bounds, NEVER finals.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import threading
from typing import Any


class AccountingFatal(BaseException):
    """Cancellation-like terminal failure, deliberately outside provider Exception recovery.

    Retrying/falling back a provider after a failed accounting commit would spend
    again. The managed entrypoint handles this explicitly as a failed execution.
    """


@dataclass
class _Execution:
    store: Any
    closed: bool = False
    poisoned: bool = False
    active: int = 0
    lock: Any = field(default_factory=threading.RLock)


_CONTEXT: ContextVar[_Execution | None] = ContextVar('kanban_usage_execution', default=None)
_NESTED: ContextVar[Any] = ContextVar('kanban_usage_physical_callback', default=None)
_DISPATCH: ContextVar[tuple] = ContextVar('kanban_usage_owned_dispatch', default=())
# One managed worker serves one turn. This restriction catches a thread which
# forgot copy_context; it never supplies authority or a store to that thread.
_required = 0
_managed_required = False
_required_lock = threading.Lock()


def _persist(state, payload):
    from agent.runtime_session_store import call_off_event_loop
    try:
        result = call_off_event_loop(state.store._apply, 'kanban.usage', payload)
    except Exception as exc:  # health: allow BLE001 -- convert storage/RPC faults into terminal, nonretryable accounting failure
        state.poisoned = True
        raise AccountingFatal('usage_persistence_failed') from exc
    if not isinstance(result, dict) or type(result.get('protocol')) is not int or result['protocol'] != 2:
        state.poisoned = True
        raise AccountingFatal('usage_protocol_ack_required')
    return result


@contextmanager
def execution_scope(store, *, protocol):
    global _required
    if type(protocol) is not int or protocol != 2:
        raise AccountingFatal('usage_protocol_required')
    if _CONTEXT.get() is not None:
        raise AccountingFatal('usage_execution_nested')
    state = _Execution(store)
    with _required_lock:
        _required += 1
    token = _CONTEXT.set(state)
    try:
        _persist(state, {'action': 'begin_execution'})
        yield state
    finally:
        try:
            with state.lock:
                state.closed = True  # copied contexts cannot issue after the root retires
                if state.active:
                    state.poisoned = True
                    raise AccountingFatal('usage_callbacks_still_active')
                if not state.poisoned:
                    _persist(state, {'action': 'close_execution'})
        finally:
            _CONTEXT.reset(token)
            with _required_lock:
                _required -= 1


def managed_scope(frame, store):
    """Compatibility staging: old bootstraps remain legacy, not retroactively v2.

    The owner must not emit usage_protocol until persistent migration is ready.
    Old workers reject the new top-level field before constructing an agent.
    """
    from contextlib import nullcontext
    if 'usage_protocol' not in frame:
        return nullcontext()
    if json.loads(frame['policy'].get('kanban_json') or 'null') is None:
        raise AccountingFatal('usage_admitted_policy_required')
    global _managed_required
    _managed_required = True  # this dedicated worker must never become unmetered again
    return execution_scope(store, protocol=frame['usage_protocol'])


def _begin(adapter, logical_id, request, *, coverage='opaque'):
    state = _CONTEXT.get()
    if state is None:
        with _required_lock:
            if _required or _managed_required:
                raise AccountingFatal('usage_context_missing')
        return None, None
    with state.lock:
        if state.closed or state.poisoned:
            raise AccountingFatal('usage_execution_unavailable')
        if _NESTED.get() is request:
            return None, None
        reply = _persist(state, dict(action='begin_request', adapter=adapter, logical_id=logical_id, coverage=coverage))
        if type(reply.get('request_ordinal')) is not int or reply['request_ordinal'] < 1:
            state.poisoned = True
            raise AccountingFatal('usage_request_ack_required')
        for witness in _DISPATCH.get():
            witness['started'] = True
        return state, reply['request_ordinal']


@contextmanager
def _owned_dispatch_scope():
    state = _CONTEXT.get()
    if state is None:
        with _required_lock:
            if _required or _managed_required:
                raise AccountingFatal('usage_context_missing')
        yield
        return
    witness = {'started': False}
    token = _DISPATCH.set((*_DISPATCH.get(), witness))
    try:
        with _callback_scope(state):
            yield
            if not witness['started']:
                state.poisoned = True
                raise AccountingFatal('usage_owned_dispatch_unmetered')
    finally:
        _DISPATCH.reset(token)


def owned_dispatch(callback, request):
    """Only built-in instrumented dispatch graphs may delegate their physical gaps.

    If a wrapper/plugin silently bypasses the seam, never certify an empty set.
    This is a local fail-closed witness, not a synthesized request or receipt.
    """
    with _owned_dispatch_scope():
        return callback(request)


async def owned_dispatch_async(callback, request):
    with _owned_dispatch_scope():
        return await callback(request)


def _known(response):
    """Explicit canonical raw fields only; no normalization/default-zero inference.

    Provider-specific names/semantics require their own tested adapter. Opaque
    responses preserve uncertainty even when every explicit counter is present.
    """
    raw = response.get('usage') if isinstance(response, dict) else getattr(response, 'usage', None)
    anthropic_usage = type(raw).__module__.startswith('anthropic.types')
    if not isinstance(raw, dict):
        # SDK usage models expose default-valued fields too. Only explicitly
        # supplied fields are evidence; SimpleNamespace has no implicit fields.
        explicit = getattr(raw, 'model_fields_set', None)
        attributes = getattr(raw, '__dict__', {})
        raw = {key: value for key, value in attributes.items() if explicit is None or key in explicit}
    # Generic input_tokens is inclusive on some wires and uncached on others.
    # Only the native Anthropic model establishes the disjoint input semantics.
    keys = ('output_tokens', 'cache_read_tokens', 'cache_write_tokens') + (('input_tokens',) if anthropic_usage else ())
    result = {key: raw[key] for key in keys if type(raw.get(key)) is int and raw[key] >= 0}
    # Anthropic names these disjoint input categories explicitly. No absent
    # category is assigned zero, and no prompt_tokens total is called uncached.
    for wire, canonical in (('cache_read_input_tokens', 'cache_read_tokens'), ('cache_creation_input_tokens', 'cache_write_tokens')):
        if canonical not in result and type(raw.get(wire)) is int and raw[wire] >= 0:
            result[canonical] = raw[wire]
    return result


def _observe(state, ordinal, response):
    if state is not None:
        _observe_usage(state, ordinal, _known(response), terminal=True)


def _observe_usage(state, ordinal, known, *, terminal, complete=False):
    if state is not None:
        with state.lock:
            if state.closed or state.poisoned:
                raise AccountingFatal('usage_execution_unavailable')
            _persist(state, dict(action='observe_request', request_ordinal=ordinal,
                                 usage=known, terminal=terminal, complete=complete))


@contextmanager
def _callback_scope(state):
    if state is None:
        yield
        return
    with state.lock:
        if state.closed or state.poisoned:
            raise AccountingFatal('usage_execution_unavailable')
        state.active += 1
    try:
        yield
    finally:
        with state.lock:
            state.active -= 1


def physical_call(callback, request, *, adapter, logical_id=None):
    state, ordinal = _begin(adapter, logical_id, request)
    token = _NESTED.set(request)
    try:
        with _callback_scope(state):
            response = callback(request)
            _observe(state, ordinal, response)
        return response
    finally:
        _NESTED.reset(token)


async def physical_call_async(callback, request, *, adapter, logical_id=None):
    state, ordinal = _begin(adapter, logical_id, request)
    token = _NESTED.set(request)
    try:
        with _callback_scope(state):
            response = await callback(request)
            _observe(state, ordinal, response)
        return response
    finally:
        _NESTED.reset(token)


def physical_stream(callback, request, *, adapter, logical_id=None):
    state, ordinal = _begin(adapter, logical_id, request)
    if state is None:
        return callback(request)  # ordinary native stream type/context manager stays untouched
    return _stream(state, ordinal, callback, request)


def _stream(state, ordinal, callback, request):
    with _callback_scope(state):
        yield from _stream_chunks(state, ordinal, callback, request)


def _stream_chunks(state, ordinal, callback, request):
    # Factory/iteration happens only after committed uncertainty. Early close
    # keeps the request unresolved; the nesting token never crosses a yield.
    known, exhausted = {}, False
    stream = None
    try:
        token = _NESTED.set(request)
        try:
            stream = iter(callback(request))
        finally:
            _NESTED.reset(token)
        while True:
            token = _NESTED.set(request)
            try:
                chunk = next(stream)
            except StopIteration:
                exhausted = True
                break
            finally:
                _NESTED.reset(token)
            for key, value in _known(chunk).items():
                known[key] = max(known.get(key, value), value)
            yield chunk
    finally:
        try:
            if exhausted or known:
                _observe_usage(state, ordinal, known, terminal=exhausted)
        finally:
            if stream is not None and callable(getattr(stream, 'close', None)):
                stream.close()
