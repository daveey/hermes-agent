"""Fence fully serialized native SDK requests, after headers/body overlays and hooks."""
import json
from urllib.parse import urlsplit

from agent.class_routing.policy import ModelRoutingError


def native_endpoint(provider):
    from hermes_cli.auth import DEFAULT_CODEX_BASE_URL
    from hermes_cli.auth_xai import DEFAULT_XAI_OAUTH_BASE_URL
    return {'anthropic': ('https://api.anthropic.com', 'anthropic_messages', '/v1/messages'),
            'openai-codex': (DEFAULT_CODEX_BASE_URL, 'codex_responses', '/responses'),
            'xai-oauth': (DEFAULT_XAI_OAUTH_BASE_URL, 'codex_responses', '/responses')}[provider]


def verify_endpoint(value, provider, *, wire=False):
    """Only canonical native HTTPS origins/paths; never log the supplied URL."""
    base, _, suffix = native_endpoint(provider)
    expected = urlsplit(base)
    try:
        actual = urlsplit(str(value))
        port = actual.port
    except ValueError as exc:
        raise ModelRoutingError('Invalid subscription endpoint') from exc
    paths = {expected.path.rstrip('/')}
    if provider == 'anthropic':
        paths.add('/v1')  # Native adapter strips this conventional base suffix.
    if wire:
        paths = {expected.path.rstrip('/') + suffix}
    if (actual.scheme != 'https' or actual.hostname != expected.hostname or port not in (None, 443)
            or actual.username is not None or actual.password is not None or actual.fragment
            or actual.query or actual.path.rstrip('/') not in paths):
        raise ModelRoutingError('Subscription route requires its canonical native HTTPS endpoint')


def verify_wire_request(agent, request):
    from agent.class_routing.gateway import verify_agent_request
    verify_agent_request(agent, {}, sync_bound=False)
    metadata = agent._subscription_class_route['metadata']
    verify_endpoint(request.url, metadata['selected_provider'], wire=True)
    credential = (agent._anthropic_api_key if agent.provider == 'anthropic' and hasattr(agent, '_anthropic_api_key')
                  else agent.api_key)
    if (request.headers.get_list('authorization') != ['Bearer ' + credential]
            or any(name in request.headers for name in ('x-api-key', 'api-key', 'proxy-authorization'))):
        raise ModelRoutingError('Subscription wire authentication differs from selected OAuth credential')
    raw = request.read()
    encoding = request.headers.get('content-encoding')
    if encoding == 'zstd':
        from compression import zstd
        raw = zstd.decompress(raw)
    elif encoding:
        raise ModelRoutingError('Unsupported subscription request encoding')
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ModelRoutingError('Subscription request requires a JSON body') from exc
    if request.method != 'POST' or not isinstance(body, dict) or body.get('model') != metadata['selected_model']:
        raise ModelRoutingError('Subscription wire model differs from selected route')


def fence_sdk_client(agent, client):
    """Wrap every HTTP transport, including proxy mounts and redirected sends.

    Unlike a request hook this executes after all hooks (including compression), and
    SDK with_options() shares the fenced HTTP client. No credentials enter diagnostics.
    """
    if not getattr(agent, '_subscription_class_route', None):
        return client
    import httpx

    class SubscriptionTransport(httpx.BaseTransport):
        def __init__(self, transport):
            self.transport = transport
            self.owner = agent
            self._subscription_fence_owner = agent

        def handle_request(self, request):
            verify_wire_request(self.owner, request)
            return self.transport.handle_request(request)

        def close(self):
            self.transport.close()

        def __getattr__(self, name):
            # Preserve the existing socket shutdown/keepalive introspection.
            return getattr(self.transport, name)

    http = getattr(client, '_client', None)
    if not isinstance(http, httpx.Client):
        raise ModelRoutingError('Subscription SDK requires a fenceable native HTTP transport')
    # Reused clients already own their fence; never build wrapper chains per turn.
    def wrap(transport):
        if transport is None or getattr(transport, '_subscription_fence_owner', None) is agent:
            return transport
        return SubscriptionTransport(transport)
    http._transport = wrap(http._transport)
    http._mounts = {pattern: wrap(transport) for pattern, transport in http._mounts.items()}
    return client
