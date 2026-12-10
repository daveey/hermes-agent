"""Authenticated operator pull metrics, independent of shared telemetry consent."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from starlette.responses import Response

from hermes_cli.observability.http_metrics import HTTP_METRICS
from hermes_cli.observability.rum import MAX_BODY_BYTES, RUM_METRICS, Batch

router = APIRouter()


@router.get("/api/metrics")
async def get_http_metrics():
    return Response(HTTP_METRICS.render() + RUM_METRICS.render(), media_type="text/plain; version=0.0.4",
                    headers={"Cache-Control": "no-store"})


@router.post("/api/metrics/rum", status_code=204)
async def post_rum(request: Request):
    # Count actual streamed bytes: Content-Length is neither required nor trusted.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, "RUM batch too large")
        body.extend(chunk)
    try:
        batch = Batch.model_validate_json(body)
    except ValidationError:
        # Validation details echo rejected inputs, which may contain PII.
        raise HTTPException(422, "Invalid RUM batch") from None
    RUM_METRICS.observe(batch)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
