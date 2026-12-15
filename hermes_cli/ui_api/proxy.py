"""HTTP-only split inside the long-lived Desktop endpoint, never a WS relay.

The UI child may disappear independently. Requests are sent once, without
redirects or retries: an interrupted mutation has an unknown outcome.
"""
from __future__ import annotations

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from hermes_cli.web_server_boundary import _is_accepted_host, should_require_auth


_HOP_HEADERS = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
                b"te", b"trailer", b"transfer-encoding", b"upgrade"}


def is_ui_path(path: str) -> bool:
    return path == "/api/profiles" or path.startswith(("/api/profiles/", "/api/plugins/"))


def validate_ui_api_port(port: int | None, *, host: str, listen_port: int) -> None:
    """This extraction supports the existing loopback session-token contract only."""
    if port is None:
        return
    if not 1 <= port <= 65535 or port == listen_port:
        raise ValueError("--ui-api-port must be 1..65535 and different from the gateway port")
    if should_require_auth(host):
        raise ValueError("--ui-api-port requires a loopback gateway bind")


def end_to_end_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    connection = {part.strip().lower() for key, value in headers if key.lower() == b"connection"
                  for part in value.split(b",")}
    return [(key, value) for key, value in headers if key.lower() not in _HOP_HEADERS | connection]


async def forward_ui_request(request: Request):
    """Return None for local routes; run after gateway auth, before plugin loading.

    Credentials are not upgraded or minted here. The UI child checks the original
    session credential and owns request-scoped consent/profile resolution.
    """
    port = getattr(request.app.state, "ui_api_port", None)
    if port is None or not is_ui_path(request.url.path):
        return None
    host = getattr(request.app.state, "bound_host", "127.0.0.1")
    if not _is_accepted_host(request.headers.get("host", ""), host):
        return JSONResponse({"detail": "Invalid Host header"}, status_code=400)
    # The UI service is not a native-ticket authority. Refuse instead of
    # laundering a scoped native principal into the deployment session token.
    if "x-hermes-gateway-ticket" in request.headers:
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    headers = [(key, value) for key, value in end_to_end_headers(request.scope["headers"])
               if key.lower() not in {b"host", b"content-length"}]
    # Preserve raw escaping and duplicate/blank query parameters. The target
    # authority is fixed; no incoming URL or header can choose another host.
    path = request.scope.get("raw_path", request.url.path.encode("utf-8"))
    query = request.scope.get("query_string", b"")
    url = httpx.URL(f"http://127.0.0.1:{port}").copy_with(raw_path=path + (b"?" + query if query else b""))
    # This fixed loopback HTTP hop never uses TLS. Building an unused default
    # SSL context per request loads trust roots synchronously on the gateway loop,
    # delaying unrelated status/WS traffic during UI polling bursts.
    client = httpx.AsyncClient(trust_env=False, verify=False, follow_redirects=False, timeout=30)
    try:
        upstream = await client.send(client.build_request(
            request.method, url, headers=headers, content=request.stream()), stream=True)
    except ClientDisconnect:
        # The upload vanished; close its upstream socket without retrying a mutation.
        await client.aclose()
        return Response(status_code=499)
    except httpx.HTTPError:
        await client.aclose()
        return JSONResponse({"detail": "UI API unavailable; request was not retried"}, status_code=503)
    except BaseException:
        await client.aclose()
        raise

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    response = StreamingResponse(body(), status_code=upstream.status_code)
    response.raw_headers = end_to_end_headers(upstream.headers.raw)
    return response
