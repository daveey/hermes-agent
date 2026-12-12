"""Disposable in-memory CP for backend-neutral unit tests.

Unconfigured transports use this peer; explicit clients, endpoints and timeouts
retain production behavior. Unknown routes fail rather than fabricating success.
"""
from contextlib import contextmanager

import httpx

from tests.hermes_cli._fake_aurora_cp import _FakeControlPlane


class InMemoryClient:
    def __init__(self, peer):
        self.client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(peer.handler))

    def request(self, method, path, *, query=None, body=None):
        from hermes_cli.control_plane import ControlPlaneError

        response = self.client.request(method, path, params=query, json=body)
        if response.status_code >= 400:
            raise ControlPlaneError(response.text, status=response.status_code, detail=response.json())
        return response.json()

    def close(self):
        self.client.close()


@contextmanager
def in_memory_aurora(monkeypatch):
    import persistence_assembly
    from hermes_cli.control_plane import configured_url
    from persistence.aurora import AuroraTransport, _backend

    peer = _FakeControlPlane()
    client = InMemoryClient(peer)
    get_client = AuroraTransport._get_client
    cache_key = _backend._probe_cache_key

    def default_client(transport):
        if (not transport._closed and transport._client is None
                and transport._base_url is None and transport._timeout is None
                and not configured_url(read_file=True)):
            with transport._lock:
                if transport._client is None:
                    transport._client = client
        return get_client(transport)

    def isolated_cache_key(transport, profile_name):
        if (type(transport) is AuroraTransport and not transport._closed
                and transport._client is None and transport._base_url is None
                and transport._timeout is None and not configured_url(read_file=True)):
            default_client(transport)
        return cache_key(transport, profile_name)

    monkeypatch.setattr(AuroraTransport, "_get_client", default_client)
    monkeypatch.setattr(_backend, "_probe_cache_key", isolated_cache_key)
    monkeypatch.setattr(_backend, "_PROBE_OK_CACHE", {})
    try:
        yield peer
    finally:
        persistence_assembly.close_all_stores()
        client.close()
