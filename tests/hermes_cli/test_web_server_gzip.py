"""Regression tests for GZipMiddleware on ``hermes_cli.web_server.app``.

Verifies that:
- Large JSON responses (>= 1 KiB) are gzip-compressed on the wire when the client
  advertises ``Accept-Encoding: gzip``, preserve ``Vary: Accept-Encoding`` (and
  merge cleanly with CORS ``Vary: Origin``), and decompress to identical JSON.
- Small responses (< 1 KiB) are not compressed and retain exact ``Content-Length``.
- Responses that already carry ``Content-Encoding: gzip`` are not double-compressed.
- Server-Sent Events (``text/event-stream``) are never gzip-compressed or buffered.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import Any

from fastapi.responses import JSONResponse, Response, StreamingResponse

from hermes_cli import web_server


async def _raw_asgi_get(
    app: Any,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], list[bytes]]:
    """Invoke ``app`` directly via ASGI and return ``(status, headers_lower, body_chunks)``
    without httpx/TestClient transparent decompression so wire bytes are measured directly.
    """
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"host", b"127.0.0.1"),
        (web_server._SESSION_HEADER_NAME.lower().encode(), web_server._SESSION_TOKEN.encode()),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode(), v.encode()))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8080),
    }

    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 0
    resp_headers: dict[str, str] = {}
    body_chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        mtype = message["type"]
        if mtype == "http.response.start":
            status_code = message["status"]
            for hk, hv in message.get("headers", ()):
                key = hk.decode("latin-1").lower()
                val = hv.decode("latin-1")
                if key in resp_headers:
                    resp_headers[key] = f"{resp_headers[key]}, {val}"
                else:
                    resp_headers[key] = val
        elif mtype == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                body_chunks.append(chunk)

    await app(scope, receive, send)
    return status_code, resp_headers, body_chunks


def _with_temp_route(path: str, endpoint):
    """Context helper: mount a temporary GET route on ``web_server.app`` and remove it cleanly."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        from fastapi.routing import APIRoute

        route = APIRoute(path, endpoint=endpoint, methods=["GET"])
        web_server.app.router.routes.insert(0, route)
        try:
            yield
        finally:
            web_server.app.router.routes[:] = [
                r for r in web_server.app.router.routes if r is not route
            ]

    return _ctx()


def test_large_json_is_gzipped_and_preserves_vary_and_exact_payload(_isolate_hermes_home):
    payload = {
        "columns": [
            {
                "name": "done",
                "tasks": [
                    {
                        "id": f"t_{i:04d}",
                        "title": f"Regression test kanban card {i}",
                        "body": "Repeated structured dashboard JSON content for gzip verification. " * 4,
                        "status": "done",
                    }
                    for i in range(80)
                ],
            }
        ],
        "source": "aurora",
    }

    async def _large_json():
        return JSONResponse(content=payload)

    with _with_temp_route("/api/_test_gzip_large_board", _large_json):
        status_plain, headers_plain, chunks_plain = asyncio.run(
            _raw_asgi_get(web_server.app, "/api/_test_gzip_large_board", {"Accept-Encoding": "identity"})
        )
        status_gz, headers_gz, chunks_gz = asyncio.run(
            _raw_asgi_get(
                web_server.app,
                "/api/_test_gzip_large_board",
                {"Accept-Encoding": "gzip", "Origin": "http://127.0.0.1"},
            )
        )

    plain_wire = b"".join(chunks_plain)
    gz_wire = b"".join(chunks_gz)

    assert status_plain == 200
    assert "content-encoding" not in headers_plain
    assert json.loads(plain_wire) == payload

    assert status_gz == 200
    assert headers_gz.get("content-encoding") == "gzip"
    assert "accept-encoding" in headers_gz.get("vary", "").lower()
    assert headers_gz.get("content-length") == str(len(gz_wire))
    assert len(gz_wire) < len(plain_wire) // 4, f"Expected >4x gzip savings, got {len(gz_wire)} vs {len(plain_wire)}"
    assert gzip.decompress(gz_wire) == plain_wire
    assert json.loads(gzip.decompress(gz_wire)) == payload


def test_small_json_response_not_gzipped(_isolate_hermes_home):
    async def _small_json():
        return JSONResponse(content={"ok": True})

    with _with_temp_route("/api/_test_gzip_small", _small_json):
        status, headers, chunks = asyncio.run(
            _raw_asgi_get(web_server.app, "/api/_test_gzip_small", {"Accept-Encoding": "gzip"})
        )

    wire = b"".join(chunks)
    assert status == 200
    assert "content-encoding" not in headers
    assert headers.get("content-length") == str(len(wire))
    assert json.loads(wire) == {"ok": True}


def test_precompressed_response_is_not_double_compressed(_isolate_hermes_home):
    raw_json = json.dumps({"items": ["precompressed payload entry"] * 200}).encode()
    pre_gz = gzip.compress(raw_json, compresslevel=6)

    async def _pre_gz_route():
        return Response(
            content=pre_gz,
            media_type="application/json",
            headers={"Content-Encoding": "gzip"},
        )

    with _with_temp_route("/api/_test_gzip_precompressed", _pre_gz_route):
        status, headers, chunks = asyncio.run(
            _raw_asgi_get(web_server.app, "/api/_test_gzip_precompressed", {"Accept-Encoding": "gzip"})
        )

    wire = b"".join(chunks)
    assert status == 200
    assert headers.get("content-encoding") == "gzip"
    assert wire == pre_gz
    assert gzip.decompress(wire) == raw_json


def test_sse_event_stream_is_never_gzipped_or_buffered(_isolate_hermes_home):
    events = [f"data: event-{i} {'x' * 512}\n\n".encode() for i in range(6)]

    async def _sse_route():
        async def _gen():
            for ev in events:
                yield ev

        return StreamingResponse(_gen(), media_type="text/event-stream")

    with _with_temp_route("/api/_test_gzip_sse", _sse_route):
        status, headers, chunks = asyncio.run(
            _raw_asgi_get(web_server.app, "/api/_test_gzip_sse", {"Accept-Encoding": "gzip"})
        )

    assert status == 200
    assert "text/event-stream" in headers.get("content-type", "").lower()
    assert "content-encoding" not in headers
    assert chunks == events
