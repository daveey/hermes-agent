"""Explicit process-operator opt-in for private request traces."""
import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from .request_tracing import Exporter


def configured_exporter(config):
    settings = (config.get("dashboard") or {}).get("request_tracing") or {}
    if settings.get("enabled") is not True:
        return Exporter()
    endpoint = settings.get("endpoint", "http://127.0.0.1:10428/insert/opentelemetry/v1/traces")
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path != "/insert/opentelemetry/v1/traces"):
        raise ValueError("Request tracing requires a credential-free loopback OTLP endpoint")
    return Exporter(endpoint=endpoint)


@asynccontextmanager
async def request_trace_lifespan(app):
    from hermes_cli.config import load_config

    exporter = configured_exporter(await asyncio.to_thread(load_config))
    app.state.request_trace_exporter = exporter
    try:
        yield
    finally:
        exporter.close()
