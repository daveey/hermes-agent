"""Owned Anthropic Messages attempts; native wire evidence, never SDK defaults. [daveey]

Only the exact native synchronous SDK on the native endpoint with a nonretrying
HTTP transport is eligible. Each stream/fallback is a separate attempt. Compatible
endpoints, custom transports and hidden retry adapters remain opaque. No opt-in.
"""
from urllib.parse import urlsplit

from agent import usage_execution as usage

_COUNTERS = {'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens'}


def owns_auxiliary(client, *, asynchronous=False):
    from agent import auxiliary_client as aux
    expected = aux.AsyncAnthropicAuxiliaryClient if asynchronous else aux.AnthropicAuxiliaryClient
    if type(client) is not expected or type(client.chat) is not aux._ChatShim:
        return False
    adapter = client.chat.completions
    if asynchronous:
        if type(adapter) is not aux._AsyncCompletionsAdapter:
            return False
        adapter = adapter._sync
    return type(adapter) is aux._AnthropicCompletionsAdapter


def _transport_single_attempt(client):
    import httpx
    import httpcore
    from anthropic._base_client import SyncHttpxClientWrapper, DefaultHttpxClient
    from agent.process_bootstrap import _shared_transport_cls
    http = client._client
    transports = [getattr(http, '_transport', None), *getattr(http, '_mounts', {}).values()]
    def single(value):
        if value is None:
            return True
        if type(value) is _shared_transport_cls():
            value = value._inner  # audited forwarding-only view; never an arbitrary wrapper
        return (type(value) is httpx.HTTPTransport
            and type(value._pool) in (httpcore.ConnectionPool, httpcore.HTTPProxy)
            and value._pool._retries == 0)
    return (type(http) in (httpx.Client, SyncHttpxClientWrapper, DefaultHttpxClient)
            and not any(http.event_hooks.values()) and all(single(value) for value in transports))


def _native_endpoint(client):
    endpoint = urlsplit(str(getattr(client, 'base_url', '')))
    return (endpoint.scheme == 'https' and endpoint.hostname == 'api.anthropic.com'
            and endpoint.port in (None, 443) and endpoint.path in ('', '/')
            and not endpoint.query and not endpoint.fragment and not endpoint.username)


def _eligible(client):
    from anthropic import Anthropic
    try:
        from anthropic.resources.messages import Messages
        return (type(client) is Anthropic and _native_endpoint(client)
            and getattr(client.with_options, '__func__', None) is Anthropic.with_options
            and type(client.messages) is Messages
            and getattr(client.messages.create, '__func__', None) is Messages.create
            and getattr(client.messages.stream, '__func__', None) is Messages.stream
            and _transport_single_attempt(client))
    except (ImportError, AttributeError, TypeError, ValueError):
        return False  # unsupported SDK/HTTP internals establish opacity, never exactness


def _merge(known, raw):
    for key, value in usage._known(raw).items():
        known[key] = max(known.get(key, value), value)


def _attempt(client, request, callback, *, streaming):
    # An outer opaque callback already owns unsupported/custom dispatch graphs.
    # Do not add its normalized summary AND this native request to the same run.
    if usage._NESTED.get() is not None:
        # Preserve copied-context/lifetime checks even when the outer callback
        # owns the gap; nesting is deduplication, never permission to spend late.
        usage._begin('anthropic/messages/nested', None, usage._NESTED.get())
        with usage._callback_scope(usage._CONTEXT.get()):
            return callback(client, None, lambda value: None)
    eligible = usage._CONTEXT.get() is not None and _eligible(client)
    state, ordinal = usage._begin('anthropic/messages/' + ('stream' if streaming else 'create'),
                                  None, request, coverage='single_attempt' if eligible else 'opaque')
    if state is None:
        return callback(client, None, lambda value: None)  # ordinary calls preserve client/retry policy
    known = {}
    terminal_wire = False
    terminal_usage = False
    no_redirect = False
    def event(value):
        nonlocal terminal_wire, terminal_usage
        kind = getattr(value, 'type', None)
        if kind == 'message_start':
            _merge(known, getattr(value, 'message', None))
        elif kind == 'message_delta':
            fields = usage._known(value)
            terminal_usage = ('output_tokens' in fields and fields['output_tokens'] >= known.get('output_tokens', 0)
                and getattr(getattr(value, 'delta', None), 'stop_reason', None) is not None)
            _merge(known, value)
        elif kind == 'message_stop':
            terminal_wire = terminal_usage
    evidence = {}
    token = usage._NESTED.set(request)
    try:
        with usage._callback_scope(state):
            scoped = client.with_options(max_retries=0) if eligible else client
            if eligible and (type(scoped) is not type(client) or scoped.max_retries != 0 or not _eligible(scoped)):
                state.poisoned = True
                raise usage.AccountingFatal('usage_retry_control_required')
            try:
                response = callback(scoped, evidence, event)
            except (Exception, KeyboardInterrupt, GeneratorExit):
                if known:
                    usage._observe_usage(state, ordinal, known, terminal=False)
                raise
            if not streaming:
                _merge(known, response)
                terminal_wire = getattr(response, 'type', None) == 'message' and getattr(response, 'stop_reason', None) is not None
            # A redirect may hide a metered attempt. Only actual transport response
            # evidence can establish that none occurred; absence is not proof.
            no_redirect = evidence.get('no_redirect') is True
            usage._observe_usage(state, ordinal, known, terminal=terminal_wire,
                complete=eligible and terminal_wire and no_redirect and _COUNTERS <= known.keys())
            return response
    finally:
        usage._NESTED.reset(token)


def create(client, request):
    def callback(scoped, evidence, event):
        # Parsed native Message retains fields_set; raw HTTP establishes redirects.
        if evidence is not None and _eligible(scoped):
            raw = scoped.messages.with_raw_response.create(**{k: v for k, v in request.items() if k != 'stream'})
            evidence['no_redirect'] = not raw.http_response.history
            return raw.parse()
        return scoped.messages.create(**{k: v for k, v in request.items() if k != 'stream'})
    return _attempt(client, request, callback, streaming=False)


def stream(client, request, consume, log_prefix, on_stream_event, on_response):
    def callback(scoped, evidence, event):
        if evidence is None:
            return consume(scoped.messages.stream, request, log_prefix, on_stream_event, on_response)
        def capture_response(response):
            # Only a real response, not a shim's missing response, establishes this.
            import httpx
            evidence['no_redirect'] = isinstance(response, httpx.Response) and not response.history
            if callable(on_response):
                on_response(response)
        return consume(scoped.messages.stream, request, log_prefix, on_stream_event,
                       capture_response, on_raw_event=event)
    return _attempt(client, request, callback, streaming=True)
