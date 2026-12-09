"""Authenticated operator pull metrics, independent of shared telemetry consent."""
from fastapi import APIRouter
from starlette.responses import Response

from hermes_cli.observability.http_metrics import HTTP_METRICS

router = APIRouter()


@router.get("/api/metrics")
async def get_http_metrics():
    return Response(HTTP_METRICS.render(), media_type="text/plain; version=0.0.4",
                    headers={"Cache-Control": "no-store"})
