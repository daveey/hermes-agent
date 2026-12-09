"""Backend-neutral identities for shared-profile route retirement fences."""

ROUTE_FENCE_PREFIX = 'gateway.retired_route.v1.'


def route_fence_key(namespace, session_id):
    return f'{ROUTE_FENCE_PREFIX}{namespace}:{session_id}'
