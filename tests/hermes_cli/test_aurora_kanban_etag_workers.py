"""Tests for AuroraKanbanClient list_workers poller cache and ETag/304 handling."""
from __future__ import annotations

import io
import urllib.error

from hermes_cli import aurora_kanban as ak
from hermes_cli.aurora_read_cache import poller_reads


def test_list_workers_poller_cache_and_etag_304(monkeypatch):
    ak.invalidate_kanban_cache()
    seen_inm: list[str | None] = []

    class _Resp:
        def __init__(self, body: bytes, etag: str):
            self._body = body
            self.headers = {"ETag": etag}

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=5.0):
        inm = req.headers.get("If-none-match") or req.headers.get("If-None-Match")
        seen_inm.append(inm)
        if inm == '"etag-workers-1"':
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"ETag": '"etag-workers-1"'}, io.BytesIO(b""))
        return _Resp(b'{"workers":[{"worker_id":"w-a2","status":"online"}]}', '"etag-workers-1"')

    monkeypatch.setattr(ak.urllib.request, "urlopen", fake_urlopen)
    cli = ak.AuroraKanbanClient(base_url="http://127.0.0.1:19876", api_token="tok-test")

    # Poller reads coalesce inside TTL
    with poller_reads():
        w1 = cli.list_workers()
        w2 = cli.list_workers()
    assert w1 == [{"worker_id": "w-a2", "status": "online"}]
    assert w2 == w1
    assert len(seen_inm) == 1

    # Non-poller read sends If-None-Match and reuses cached payload on 304
    w3 = cli.list_workers()
    assert w3 == w1
    assert seen_inm == [None, '"etag-workers-1"']
