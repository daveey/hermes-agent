"""Wire-copy hydration for Aurora Control Plane ``blob://<id>`` image URIs.

When a multimodal message with an inline ``data:image/...;base64,...`` part is
persisted to Aurora Control Plane, the control plane offloads the binary bytes
to S3 and rewrites the URL in stored content to ``blob://<blob_id>``.

When that session is later reloaded from Aurora, external LLM providers reject
raw ``blob://`` URIs (Anthropic returns ``HTTP 400: Only HTTPS URLs are
supported``; OpenAI Codex rejects non-base64 ``input_image.image_url``).

This module rehydrates ``blob://<id>`` image parts into inline base64 data URLs
on the outbound wire copy only (leaving persisted history lightweight and
``db_row_snapshot`` hashes intact). Results are cached in a small bounded LRU
so prompt-cache prefixes stay byte-identical across turns. Any blob that cannot
be fetched or validated degrades to a ``[screenshot]`` text placeholder so a
missing or unreadable blob can never wedge a session in a permanent 400 loop.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import logging
import re
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

BLOB_URI_PREFIX = "blob://"
_MAX_BLOB_BYTES = 20 * 1024 * 1024
_CACHE_MAX_ENTRIES = 32
_BLOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_IMAGE_PART_TYPES = frozenset({"image_url", "input_image"})

BlobFetcher = Callable[[str], Optional[tuple[bytes, str]]]

_CACHE_LOCK = threading.Lock()
_BLOB_DATA_URL_CACHE: OrderedDict[str, str] = OrderedDict()


def clear_blob_cache() -> None:
    """Clear the in-process blob hydration LRU cache (primarily for tests)."""
    with _CACHE_LOCK:
        _BLOB_DATA_URL_CACHE.clear()


def _default_fetch_blob(blob_id: str) -> Optional[tuple[bytes, str]]:
    from hermes_cli.aurora_env import DEFAULT_CP_URL, resolve_cp_token, resolve_cp_url
    from hermes_cli.control_plane import ControlPlaneClient

    url = resolve_cp_url(read_file=True, default=DEFAULT_CP_URL) or DEFAULT_CP_URL
    token = resolve_cp_token(read_file=True)
    return ControlPlaneClient(url, token=token).get_blob(blob_id, max_bytes=_MAX_BLOB_BYTES)


def resolve_blob_image_url(
    url: str,
    *,
    fetcher: Optional[BlobFetcher] = None,
) -> Optional[str]:
    """Resolve a ``blob://<id>`` URI to a ``data:image/...;base64,...`` URL, or ``None``."""
    if not isinstance(url, str) or not url.startswith(BLOB_URI_PREFIX):
        return None
    blob_id = url[len(BLOB_URI_PREFIX):].strip()
    if not blob_id or _BLOB_ID_RE.fullmatch(blob_id) is None:
        logger.warning("blob_image_hydration: invalid blob id in %r; degrading to text placeholder", url)
        return None

    use_cache = fetcher is None
    if use_cache:
        with _CACHE_LOCK:
            cached = _BLOB_DATA_URL_CACHE.get(blob_id)
            if cached is not None:
                _BLOB_DATA_URL_CACHE.move_to_end(blob_id)
                return cached

    fetch = fetcher or _default_fetch_blob
    try:
        fetched = fetch(blob_id)
    except Exception:
        logger.warning("blob_image_hydration: failed to fetch blob %s; degrading to text placeholder", blob_id, exc_info=True)
        return None

    if not fetched:
        logger.warning("blob_image_hydration: blob %s returned empty; degrading to text placeholder", blob_id)
        return None

    raw, content_type = fetched
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        logger.warning("blob_image_hydration: blob %s had no bytes; degrading to text placeholder", blob_id)
        return None
    if len(raw) > _MAX_BLOB_BYTES:
        logger.warning(
            "blob_image_hydration: blob %s is %d bytes (> %d limit); degrading to text placeholder",
            blob_id, len(raw), _MAX_BLOB_BYTES,
        )
        return None

    media_type = str(content_type or "").split(";", 1)[0].strip().lower()
    if not media_type.startswith("image/"):
        logger.warning(
            "blob_image_hydration: blob %s has non-image content-type %r; degrading to text placeholder",
            blob_id, content_type,
        )
        return None

    data_url = f"data:{media_type};base64,{base64.b64encode(bytes(raw)).decode('ascii')}"
    if use_cache:
        with _CACHE_LOCK:
            _BLOB_DATA_URL_CACHE[blob_id] = data_url
            _BLOB_DATA_URL_CACHE.move_to_end(blob_id)
            while len(_BLOB_DATA_URL_CACHE) > _CACHE_MAX_ENTRIES:
                _BLOB_DATA_URL_CACHE.popitem(last=False)
    return data_url


def _hydrate_part(
    part: Any,
    *,
    fetcher: Optional[BlobFetcher] = None,
) -> tuple[Any, bool]:
    if not isinstance(part, dict):
        return part, False
    ptype = part.get("type")

    if ptype in _IMAGE_PART_TYPES:
        val = part.get("image_url")
        if isinstance(val, dict):
            url = val.get("url")
            if isinstance(url, str) and url.startswith(BLOB_URI_PREFIX):
                data_url = resolve_blob_image_url(url, fetcher=fetcher)
                if data_url is not None:
                    return {**part, "image_url": {**val, "url": data_url}}, True
                return {"type": "text", "text": "[screenshot]"}, True
        elif isinstance(val, str) and val.startswith(BLOB_URI_PREFIX):
            data_url = resolve_blob_image_url(val, fetcher=fetcher)
            if data_url is not None:
                return {**part, "image_url": data_url}, True
            return {"type": "text", "text": "[screenshot]"}, True

    elif ptype == "image":
        src = part.get("source")
        if isinstance(src, dict) and src.get("type") == "url":
            url = src.get("url")
            if isinstance(url, str) and url.startswith(BLOB_URI_PREFIX):
                data_url = resolve_blob_image_url(url, fetcher=fetcher)
                if data_url is not None:
                    header, _, b64data = data_url.partition(",")
                    media_type = header.split(":", 1)[1].split(";", 1)[0]
                    return {
                        **part,
                        "source": {"type": "base64", "media_type": media_type, "data": b64data},
                    }, True
                return {"type": "text", "text": "[screenshot]"}, True

    return part, False


def hydrate_blob_image_urls(
    api_messages: list[dict[str, Any]],
    *,
    fetcher: Optional[BlobFetcher] = None,
) -> int:
    """Rehydrate ``blob://`` image parts on *api_messages* in place (copy-on-write per part).

    Returns the number of ``blob://`` image parts rewritten (hydrated or degraded).
    """
    rewritten = 0
    for msg in api_messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        is_mm_env = (
            isinstance(content, dict)
            and bool(content.get("_multimodal"))
            and isinstance(content.get("content"), list)
        )
        parts = content["content"] if is_mm_env else content
        if not isinstance(parts, list):
            continue
        changed = False
        new_parts: list[Any] = []
        for part in parts:
            updated, part_changed = _hydrate_part(part, fetcher=fetcher)
            if part_changed:
                changed = True
                rewritten += 1
            new_parts.append(updated)
        if changed:
            msg["content"] = {**content, "content": new_parts} if is_mm_env else new_parts
    return rewritten


def convert_media_url_to_anthropic_block(
    url: str,
    anth_type: str,
    default_media_type: str,
    *,
    fetcher: Optional[BlobFetcher] = None,
) -> dict[str, Any]:
    """Build an Anthropic image/video block from an OpenAI media URL, hydrating ``blob://`` refs."""
    if isinstance(url, str) and url.startswith(BLOB_URI_PREFIX):
        resolved = resolve_blob_image_url(url, fetcher=fetcher)
        if resolved is None:
            return {"type": "text", "text": "[screenshot]"}
        url = resolved
    media_type = default_media_type
    if isinstance(url, str) and url.startswith("data:"):
        header, _, b64data = url.partition(",")
        if ":" in header and ";" in header:
            media_type = header.split(":", 1)[1].split(";", 1)[0]
        source: dict[str, Any] = {"type": "base64", "media_type": media_type, "data": b64data}
    else:
        source = {"type": "url", "url": url}
    return {"type": anth_type, "source": source}
