"""Conditional browse responses, always validated against a fresh authority read.

No retained rich/session-owner response cache: an ETag saves response bandwidth
without hiding deletion, profile changes, or authority refusal behind a TTL.
"""
import hashlib
import json

from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response


def conditional_browse(payload, request):
    if request is None:  # direct Python consumers keep their existing return type
        return payload
    body = json.dumps(jsonable_encoder(payload), ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Authorization, Cookie"}
    candidates = request.headers.get("if-none-match", "").split(",")
    if any(value.strip().removeprefix("W/") in (etag, "*") for value in candidates):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)
