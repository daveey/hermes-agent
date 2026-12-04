"""Stage B Aurora Kanban & Workers control-plane adapter.

Translates ``hermes-control-plane`` HTTP API responses (``/v1/cards``, ``/v1/lanes``,
``/v1/workers``, ``/v1/cards/{id}/{action}``) into the JSON shapes expected by:
  - Runners Workers panel (``GET /api/plugins/runners/v1/fleet``)
  - Kanban CLI, agent tools, and session panel helpers

Also provides feature-flag helpers (``HERMES_AURORA_KANBAN=1``,
``HERMES_AURORA_CP_URL=http://127.0.0.1:8780``).

Pure stdlib only so it can be imported from ``hermes-agent``, ``plugins/runners``,
or standalone worker tooling without pulling in extra runtime dependencies.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
from datetime import UTC, datetime
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping
import urllib.error
import urllib.parse
import urllib.request

_log = logging.getLogger(__name__)

from hermes_cli import aurora_env
from hermes_cli.aurora_pytest_guard import (
    env_files_allowed_under_pytest as _env_files_allowed_under_pytest,
    is_live_control_plane_url as _is_live_control_plane_url,
    pytest_live_aurora_blocked as _pytest_live_aurora_blocked,
)
from hermes_cli.control_plane import ControlPlaneError, build_lease_complete_body
from hermes_cli.aurora_read_cache import (
    BoundedTTLCache,
    SingleFlightTTLCache,
    decode_json_bytes,
    encode_json_bytes,
    poller_reads_active,
)

DEFAULT_CP_URL = aurora_env.DEFAULT_CP_URL
_KANBAN_READ_CACHE_TTL_S = 2.5
# Negative entries never outlive positive ones: a card created elsewhere must
# appear to pollers within the same window as any other card change.
CARD_404_TTL_S = _KANBAN_READ_CACHE_TTL_S
_CARD_404_MAX_ENTRIES = 2048
_CARD_LIST_CACHE = SingleFlightTTLCache(max_entries=256)
_CARD_DETAIL_CACHE = SingleFlightTTLCache(max_entries=512)
_CARD_404_CACHE = BoundedTTLCache(max_entries=_CARD_404_MAX_ENTRIES)
_CARD_STAMP_TTL_S = 5.0
_CARD_STAMP_DETAIL_TTL_S = 120.0
_CARD_STAMP_CACHE = BoundedTTLCache(max_entries=1024)
_CARD_STAMP_DETAIL_CACHE = BoundedTTLCache(max_entries=512)
# Panel link hydration (wait targets / parent refs) only renders cosmetic UI metadata;
# caching 404s for 60s avoids hammering CP for deleted or malformed referenced card IDs
# while keeping direct get_card() CARD_404_TTL_S <= _KANBAN_READ_CACHE_TTL_S.
_PANEL_LINK_404_TTL_S = 60.0
_PANEL_LINK_404_CACHE = BoundedTTLCache(max_entries=1024)
_WORKERS_LIST_CACHE = SingleFlightTTLCache(max_entries=16)
_WORKERS_LIST_TTL_S = 5.0
_ETAG_PATHS = frozenset({"/v1/cards", "/v1/workers"})
_ETAG_CARD_NON_DETAIL_TAILS = frozenset({"wait-history", "throughput"})
_ETAG_CACHE_MAX = 1024
_ETAG_LOCK = threading.Lock()
_ETAG_CACHE: OrderedDict[tuple[str, str], tuple[str, dict[str, Any]]] = OrderedDict()
_SUBCLASS_SCOPE_IDS = itertools.count(1)


def _is_etag_path(path: str) -> bool:
    if path in _ETAG_PATHS:
        return True
    if path.startswith("/v1/cards/"):
        tail = path[len("/v1/cards/"):]
        return bool(tail) and "/" not in tail and tail not in _ETAG_CARD_NON_DETAIL_TAILS
    return False


def _card_list_stamp(card: Mapping[str, Any]) -> tuple[Any, ...] | None:
    """Compact mutation fingerprint from a card row for stamp-keyed detail reuse."""
    version = card.get("version")
    updated = card.get("updated_at")
    if version is None and not updated:
        return None
    raw_unmet_ids = card.get("unmet_dependency_ids")
    unmet_ids = tuple(str(x) for x in raw_unmet_ids) if isinstance(raw_unmet_ids, list) else ()
    return (
        version,
        updated,
        card.get("status"),
        card.get("comment_count"),
        card.get("run_count"),
        card.get("current_run_id"),
        card.get("last_heartbeat_at"),
        card.get("unmet_dependencies"),
        unmet_ids,
        card.get("spent_tokens"),
        card.get("spent_usd"),
        card.get("owning_session_id"),
    )


def _card_404_ttl_s() -> float:
    return max(0.0, float(CARD_404_TTL_S))


class _CardNotFoundSentinel:
    __slots__ = ("entry",)

    def __init__(self, entry: tuple[str, bytes | None]) -> None:
        self.entry = entry


def _encode_404_entry(exc: AuroraKanbanError) -> tuple[str, bytes | None]:
    detail_raw: bytes | None = None
    if exc.detail is not None:
        try:
            detail_raw = encode_json_bytes(exc.detail)
        except (TypeError, ValueError):
            detail_raw = encode_json_bytes(str(exc.detail))
    return str(exc), detail_raw


def _raise_cached_404(entry: tuple[str, bytes | None]) -> None:
    message, detail_raw = entry
    detail = decode_json_bytes(detail_raw) if detail_raw is not None else None
    raise AuroraKanbanError(404, message, detail=detail)


def invalidate_kanban_cache(card_id: str | None = None) -> None:
    """Evict cached Aurora kanban reads immediately after a write."""
    global _OPEN_CARDS_CACHE
    _CARD_LIST_CACHE.invalidate()
    if card_id:
        cid = str(card_id)
        _CARD_DETAIL_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == cid)
        _CARD_404_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == cid)
        _CARD_STAMP_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == cid)
        _CARD_STAMP_DETAIL_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == cid)
        _PANEL_LINK_404_CACHE.invalidate(lambda k: isinstance(k, tuple) and len(k) >= 2 and k[1] == cid)
        quoted_cid = urllib.parse.quote(cid, safe="")
        detail_suffix = f"/v1/cards/{quoted_cid}"
        with _ETAG_LOCK:
            for ek in list(_ETAG_CACHE.keys()):
                ek_url = ek[0]
                ek_path = urllib.parse.urlsplit(ek_url).path
                if ek_path == "/v1/cards" or ek_path == detail_suffix:
                    _ETAG_CACHE.pop(ek, None)
    else:
        _CARD_DETAIL_CACHE.invalidate()
        _CARD_404_CACHE.invalidate()
        _CARD_STAMP_CACHE.invalidate()
        _CARD_STAMP_DETAIL_CACHE.invalidate()
        _PANEL_LINK_404_CACHE.invalidate()
        _WORKERS_LIST_CACHE.invalidate()
        with _ETAG_LOCK:
            _ETAG_CACHE.clear()
    _OPEN_CARDS_CACHE = None


invalidate_card_cache = invalidate_kanban_cache

VALID_CARD_ACTIONS: frozenset[str] = frozenset({
    "release",
    "reclaim",
    "unblock",
    "retry",
    "approve",
    "archive",
    "cancel",
})
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "archived", "cancelled"})
UNSEEN_MS = 10 * 60 * 1000
METRICS_STALE_MS = 2 * 60 * 1000
_CARD_SUMMARY_PREVIEW_CHARS = 200

_NONHUMAN_BLOCK_KINDS: frozenset[str] = frozenset({"dependency", "time", "transient", "assignment"})
_SCHEDULED_UNTIL_RE = re.compile(
    r"SCHEDULED_UNTIL=(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?",
    re.IGNORECASE,
)
_CARD_ID_RE = re.compile(r"\bt_[0-9a-f]{8,}\b")
_DEPLOY_TEXT_RE = re.compile(
    r"\bdeploy(?:ment)?\b|\brollout\b|\brollover\b|\bmerge-base\b|\bcore-update\b",
    re.IGNORECASE,
)
_GITHUB_URL_REPO_RE = re.compile(r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?(?:[/#?]|$)")

_WAIT_HIST_CACHE: dict[str, tuple[float, dict[str, list[float]]]] = {}
_WAIT_HIST_TTL_S = 300.0
_OPEN_CARDS_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_OPEN_CARDS_CACHE_TTL_S = 3.0


class AuroraKanbanError(RuntimeError):
    """Raised when a control-plane HTTP call fails or returns an invalid payload."""

    def __init__(self, status: int | None, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail

    @property
    def status_code(self) -> int | None:
        return self.status


_ENV_FILE_CACHE = aurora_env._ENV_FILE_CACHE
_load_aurora_env_file = aurora_env.load_aurora_env_file


def _env_lookup(keys: tuple[str, ...], env: Mapping[str, str] | None = None) -> str:
    return aurora_env.env_lookup(keys, env)


def is_primary(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``HERMES_AURORA_PRIMARY=1`` makes Aurora the sole primary store (no SQLite fallback)."""
    src = os.environ if env is None else env
    raw = src.get("HERMES_AURORA_PRIMARY")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in aurora_env.TRUTHY
    if env is not None:
        return False
    file_env = _load_aurora_env_file()
    raw_file = str(file_env.get("HERMES_AURORA_PRIMARY") or "").strip().lower()
    return raw_file in aurora_env.TRUTHY


def is_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when Aurora control-plane adapter is enabled via env or ``aurora-cp.env``."""
    src = os.environ if env is None else env
    explicit = src.get("HERMES_AURORA_KANBAN")
    if explicit is not None and str(explicit).strip() != "":
        return str(explicit).strip().lower() in aurora_env.TRUTHY
    primary = src.get("HERMES_AURORA_PRIMARY")
    if primary is not None and str(primary).strip() != "":
        if str(primary).strip().lower() in aurora_env.TRUTHY:
            return True
    if env is not None:
        return False
    file_env = _load_aurora_env_file()
    raw = str(file_env.get("HERMES_AURORA_KANBAN") or "").strip().lower()
    if raw:
        return raw in aurora_env.TRUTHY
    if str(file_env.get("HERMES_AURORA_PRIMARY") or "").strip().lower() in aurora_env.TRUTHY:
        return True
    # If aurora-cp.env is present with a control-plane token (hub/worker), default to Aurora on.
    return bool(aurora_env.first_nonempty(aurora_env.AURORA_TOKEN_ENV_KEYS, file_env))


is_aurora_kanban_enabled = is_enabled


def control_plane_url(env: Mapping[str, str] | None = None) -> str:
    """Resolve the Aurora control-plane base URL (default ``http://127.0.0.1:8780``)."""
    url = _env_lookup(aurora_env.AURORA_URL_ENV_KEYS, env) or DEFAULT_CP_URL
    return url.rstrip("/")


def control_plane_token(env: Mapping[str, str] | None = None) -> str | None:
    """Resolve the optional Bearer API token for Aurora control-plane calls."""
    tok = _env_lookup(aurora_env.AURORA_TOKEN_ENV_KEYS, env)
    return tok or None


class AuroraKanbanClient:
    """Thread-safe HTTP client for ``hermes-control-plane`` ``/v1/*`` Kanban & Workers endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_token: str | None = None,
        timeout_s: float = 10.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.base_url = (base_url or control_plane_url(env)).rstrip("/")
        self.api_token = api_token if api_token is not None else control_plane_token(env)
        self.timeout_s = float(timeout_s)

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        publisher_token: str | None = None,
    ) -> dict[str, Any]:
        if _pytest_live_aurora_blocked() and _is_live_control_plane_url(self.base_url):
            raise AuroraKanbanError(
                None,
                f"Refusing live Aurora Control Plane call ({method} {self.base_url}{path}) inside pytest. "
                "Mock the client, bind a test server on an ephemeral port, or set HERMES_AURORA_ALLOW_IN_PYTEST=1.",
            )
        url = f"{self.base_url}{path}"
        if query:
            params = {
                k: str(v).lower() if isinstance(v, bool) else str(v)
                for k, v in query.items()
                if v is not None
            }
            if params:
                url = f"{url}?{urllib.parse.urlencode(params)}"
        method_up = method.upper()
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if publisher_token:
            headers["X-Hermes-Publisher-Token"] = publisher_token
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        use_etag = method_up == "GET" and _is_etag_path(path)
        etag_key: tuple[str, str] | None = None
        cached_payload: dict[str, Any] | None = None
        if use_etag:
            tok_hash = hashlib.sha256((self.api_token or "").encode("utf-8")).hexdigest()[:16]
            etag_key = (url, tok_hash)
            with _ETAG_LOCK:
                entry = _ETAG_CACHE.get(etag_key)
                if entry is not None:
                    _ETAG_CACHE.move_to_end(etag_key)
                    headers["If-None-Match"] = entry[0]
                    cached_payload = entry[1]
        req = urllib.request.Request(url, data=data, method=method_up, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                result = parsed if isinstance(parsed, dict) else {"data": parsed}
                if use_etag and etag_key is not None:
                    resp_headers = getattr(resp, "headers", None)
                    etag = resp_headers.get("ETag") if resp_headers is not None and hasattr(resp_headers, "get") else None
                    if etag:
                        with _ETAG_LOCK:
                            _ETAG_CACHE[etag_key] = (str(etag), copy.deepcopy(result))
                            _ETAG_CACHE.move_to_end(etag_key)
                            while len(_ETAG_CACHE) > _ETAG_CACHE_MAX:
                                _ETAG_CACHE.popitem(last=False)
                return result
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and cached_payload is not None:
                return copy.deepcopy(cached_payload)
            raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc.reason)
            detail: Any = raw_err
            try:
                detail = json.loads(raw_err)
            except ValueError:
                pass
            raise AuroraKanbanError(exc.code, f"HTTP {exc.code} {method} {path}: {raw_err}", detail=detail) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise AuroraKanbanError(None, f"Request failed {method} {path}: {exc}") from exc

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/healthz")

    def ready(self) -> dict[str, Any]:
        return self._request("GET", "/readyz")

    def metrics(self) -> dict[str, Any]:
        return self._request("GET", "/v1/metrics")

    def _cache_scope(self) -> str:
        if type(self) is AuroraKanbanClient:
            return self.base_url
        # Subclasses (fakes, adapters) get a never-reused per-instance scope:
        # id(self) is recycled after GC and would serve another client's rows.
        scope = self.__dict__.get("_aurora_cache_scope")
        if scope is None:
            scope = f"sub:{next(_SUBCLASS_SCOPE_IDS)}"
            self.__dict__["_aurora_cache_scope"] = scope
        return scope

    def list_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        owning_session_id: str | None = None,
        include_terminal: bool = False,
        limit: int = 500,
        offset: int = 0,
        tenant: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        clamped_limit = max(1, min(int(limit), 500))
        clamped_offset = max(0, int(offset))
        cache_key = (
            self._cache_scope(),
            status or "",
            lane or "",
            owning_session_id or "",
            bool(include_terminal),
            clamped_limit,
            clamped_offset,
            tenant or "",
            bool(include_archived),
        )

        def _fetch_bytes() -> bytes:
            query: dict[str, Any] = {
                "status": status,
                "lane": lane,
                "owning_session_id": owning_session_id,
                "include_terminal": include_terminal,
                "limit": clamped_limit,
            }
            if clamped_offset > 0:
                query["offset"] = clamped_offset
            if tenant:
                query["tenant"] = tenant
            if include_archived:
                query["include_archived"] = "1"
            gen_stamps = _CARD_STAMP_CACHE.generation()
            payload = self._request("GET", "/v1/cards", query=query)
            cards = payload.get("cards")
            card_list = list(cards) if isinstance(cards, list) else []
            scope = self._cache_scope()
            seen_ids: set[str] = set()
            for item in card_list:
                if isinstance(item, Mapping):
                    item_id = str(item.get("id") or "")
                    stamp = _card_list_stamp(item) if item_id else None
                    if item_id and stamp is not None:
                        seen_ids.add(item_id)
                        _CARD_STAMP_CACHE.put((scope, item_id), stamp, ttl_s=_CARD_STAMP_TTL_S, expected_gen=gen_stamps)
            if (
                not status
                and not lane
                and not owning_session_id
                and not tenant
                and not include_terminal
                and clamped_offset == 0
                and len(card_list) < clamped_limit
            ):
                _CARD_STAMP_CACHE.invalidate(
                    lambda k: isinstance(k, tuple) and len(k) >= 2 and k[0] == scope and k[1] not in seen_ids
                )
            return encode_json_bytes(card_list)

        if not poller_reads_active():
            return decode_json_bytes(_fetch_bytes())
        raw = _CARD_LIST_CACHE.get_or_fetch(cache_key, _fetch_bytes, ttl_s=_KANBAN_READ_CACHE_TTL_S)
        return decode_json_bytes(raw)

    def get_card(self, card_id: str) -> dict[str, Any]:
        cid = str(card_id)
        if not poller_reads_active():
            # Fresh read: fences (_continue_refusal), read-modify-write and CAS
            # callers must observe other processes' writes immediately.
            return self._request("GET", f"/v1/cards/{urllib.parse.quote(cid, safe='')}")
        cache_key = (self._cache_scope(), cid)
        neg_ttl = _card_404_ttl_s()
        if neg_ttl > 0:
            hit, neg_entry = _CARD_404_CACHE.get(cache_key)
            if hit:
                _raise_cached_404(neg_entry)
        stamp_hit, known_stamp = _CARD_STAMP_CACHE.get(cache_key)
        if stamp_hit and known_stamp is not None:
            det_hit, det_bytes = _CARD_STAMP_DETAIL_CACHE.get((cache_key[0], cid, known_stamp))
            if det_hit and isinstance(det_bytes, bytes):
                return decode_json_bytes(det_bytes)

        def _fetch_bytes() -> bytes | _CardNotFoundSentinel:
            if neg_ttl > 0:
                hit_inner, neg_inner = _CARD_404_CACHE.get(cache_key)
                if hit_inner:
                    return _CardNotFoundSentinel(neg_inner)
            gen_before = _CARD_404_CACHE.generation()
            gen_detail = _CARD_STAMP_DETAIL_CACHE.generation()
            try:
                payload = self._request("GET", f"/v1/cards/{urllib.parse.quote(cid, safe='')}")
            except AuroraKanbanError as exc:
                if exc.status == 404:
                    entry = _encode_404_entry(exc)
                    if neg_ttl > 0:
                        _CARD_404_CACHE.put(cache_key, entry, ttl_s=neg_ttl, expected_gen=gen_before)
                    return _CardNotFoundSentinel(entry)
                raise
            encoded = encode_json_bytes(payload)
            card_obj = payload.get("card") if isinstance(payload, Mapping) else None
            if isinstance(card_obj, Mapping):
                card_stamp = _card_list_stamp(card_obj)
                if card_stamp is not None:
                    _CARD_STAMP_DETAIL_CACHE.put(
                        (cache_key[0], cid, card_stamp),
                        encoded,
                        ttl_s=_CARD_STAMP_DETAIL_TTL_S,
                        expected_gen=gen_detail,
                    )
            return encoded

        raw = _CARD_DETAIL_CACHE.get_or_fetch(
            cache_key,
            _fetch_bytes,
            ttl_s=_KANBAN_READ_CACHE_TTL_S,
            should_cache=lambda v: isinstance(v, bytes),
        )
        if isinstance(raw, _CardNotFoundSentinel):
            _raise_cached_404(raw.entry)
        return decode_json_bytes(raw)

    def get_wait_history(
        self,
        *,
        kind: str | None = None,
        target: str | None = None,
        limit_per_target: int = 20,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/v1/cards/wait-history",
            query={
                "kind": kind,
                "target": target,
                "limit_per_target": int(limit_per_target),
            },
        )

    def create_card(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("POST", "/v1/cards", body=payload)
        invalidate_kanban_cache()
        return res

    def update_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("PATCH", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}", body=payload)
        invalidate_kanban_cache(card_id)
        return res

    def add_dependency(self, parent_id: str, child_id: str) -> dict[str, Any]:
        res = self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(parent_id, safe='')}/dependencies",
            body={"child_id": child_id},
        )
        invalidate_kanban_cache(parent_id)
        invalidate_kanban_cache(child_id)
        return res

    def remove_dependency(self, parent_id: str, child_id: str) -> dict[str, Any]:
        res = self._request(
            "DELETE",
            f"/v1/cards/{urllib.parse.quote(parent_id, safe='')}/dependencies/{urllib.parse.quote(child_id, safe='')}",
        )
        invalidate_kanban_cache(parent_id)
        invalidate_kanban_cache(child_id)
        return res

    def card_action(
        self,
        card_id: str,
        action: str,
        *,
        actor: str = "user",
        note: str | None = None,
    ) -> dict[str, Any]:
        if action not in VALID_CARD_ACTIONS:
            raise ValueError(f"unsupported card action {action!r}; expected one of {sorted(VALID_CARD_ACTIONS)}")
        body: dict[str, Any] = {"actor": actor}
        if note is not None:
            body["note"] = note
        res = self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/{action}",
            body=body,
        )
        invalidate_kanban_cache(card_id)
        return res

    def add_comment(self, card_id: str, body: str, *, author: str = "user",
                    idempotency_key: str | None = None, expected_version: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"author": author, "body": body}
        if idempotency_key is not None:
            payload['idempotency_key'] = idempotency_key
        if expected_version is not None:
            payload['expected_version'] = expected_version
        res = self._request(
            "POST",
            f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/comments",
            body=payload,
        )
        invalidate_kanban_cache(card_id)
        return res

    def schedule_card(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``POST /v1/cards/{id}/schedule``: park with wake/deadline (lease-fenced when the payload carries one)."""
        res = self._request("POST", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/schedule", body=dict(payload))
        invalidate_kanban_cache(card_id)
        return res

    def list_attachments(self, card_id: str) -> list[dict[str, Any]]:
        out = self._request("GET", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/attachments")
        items = out.get("attachments", out.get("data")) if isinstance(out, dict) else out
        return list(items or [])

    def upload_attachment(self, card_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("POST", f"/v1/cards/{urllib.parse.quote(card_id, safe='')}/attachments", body=dict(payload))
        invalidate_kanban_cache(card_id)
        return res

    def _lease_post(self, run_id: str, verb: str, body: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("POST", f"/v1/leases/{urllib.parse.quote(run_id, safe='')}/{verb}",
                            body={k: v for k, v in body.items() if v is not None})
        if verb != "heartbeat":
            invalidate_kanban_cache()
        return res

    def lease_heartbeat(self, run_id: str, lease_token: str, *, worker_id: str | None = None,
                        lease_ttl_seconds: int | None = None, session_id: str | None = None,
                        phase: str | None = None, phase_detail: str | None = None) -> dict[str, Any]:
        return self._lease_post(run_id, "heartbeat", {"lease_token": lease_token, "worker_id": worker_id,
                                                      "lease_ttl_seconds": lease_ttl_seconds, "session_id": session_id,
                                                      "phase": phase,
                                                      "phase_detail": phase_detail if phase is not None else None})

    def lease_complete(self, run_id: str, lease_token: str, *, summary: str | None = None, result: str | None = None,
                       next_status: str = "done", metadata: dict[str, Any] | None = None,
                       session_id: str | None = None, completion: dict[str, Any] | None = None,
                       exit_envelope: dict[str, Any] | None = None,
                       completion_outcome: str | None = None) -> dict[str, Any]:
        body = build_lease_complete_body(
            lease_token,
            summary=summary,
            result=result,
            next_status=next_status,
            metadata=metadata,
            session_id=session_id,
            completion=completion,
            exit_envelope=exit_envelope,
            completion_outcome=completion_outcome,
        )
        return self._lease_post(run_id, "complete", body)

    def lease_block(self, run_id: str, lease_token: str, *, block_kind: str = "human", question: str = "Blocked",
                    choices: list[dict[str, Any]] | None = None, human_request: dict[str, Any] | None = None,
                    session_id: str | None = None, clear_authority: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "lease_token": lease_token, "block_kind": block_kind,
            "question": question, "choices": list(choices or []),
            "human_request": human_request, "session_id": session_id or None,
        }
        if clear_authority:
            body["clear_authority"] = clear_authority
        return self._lease_post(run_id, "block", body)

    def list_lanes(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/lanes")
        lanes = payload.get("lanes")
        return list(lanes) if isinstance(lanes, list) else []

    def upsert_lane(self, lane_name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("PUT", f"/v1/lanes/{urllib.parse.quote(lane_name, safe='')}", body=payload)
        invalidate_kanban_cache()
        return res

    def list_workers(self) -> list[dict[str, Any]]:
        def _fetch_bytes() -> bytes:
            payload = self._request("GET", "/v1/workers")
            workers = payload.get("workers")
            return encode_json_bytes(list(workers) if isinstance(workers, list) else [])

        if not poller_reads_active():
            return decode_json_bytes(_fetch_bytes())
        raw = _WORKERS_LIST_CACHE.get_or_fetch(self._cache_scope(), _fetch_bytes, ttl_s=_WORKERS_LIST_TTL_S)
        return decode_json_bytes(raw)

    def heartbeat_worker(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self._request("POST", "/v1/workers/heartbeat", body=payload)
        _WORKERS_LIST_CACHE.invalidate()
        return res


# --- Timestamp & field translation helpers -----------------------------------


def _parse_iso_epoch_s(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value / 1000) if value > 10_000_000_000 else int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def _parse_iso_epoch_ms(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if value > 10_000_000_000 else int(value * 1000)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _card_age(created_s: int | None, started_s: int | None, completed_s: int | None, now_s: int) -> dict[str, int | None]:
    return {
        "created_age_seconds": max(0, now_s - created_s) if created_s is not None else None,
        "started_age_seconds": max(0, now_s - started_s) if started_s is not None else None,
        "time_to_complete_seconds": (
            max(0, completed_s - started_s)
            if completed_s is not None and started_s is not None
            else None
        ),
    }


def _parse_human_request_arg(raw: Any) -> dict[str, Any] | None:
    """Normalize a ``human_request`` dict or JSON-object string; return ``None`` if absent/invalid."""
    if isinstance(raw, Mapping):
        out = dict(raw)
        return out if out else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict) and parsed:
                    return parsed
            except (ValueError, TypeError):
                return None
    return None


def _extract_choices_from_hr(explicit_choices: Any, hr: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return normalized choice dicts from explicit ``choices`` or ``human_request['choices']``."""
    raw: list[Any] = list(explicit_choices) if isinstance(explicit_choices, (list, tuple)) and explicit_choices else []
    if not raw and isinstance(hr, Mapping) and isinstance(hr.get("choices"), list):
        raw = list(hr["choices"])
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, ch in enumerate(raw):
        if isinstance(ch, Mapping):
            lbl = str(ch.get("label") or "").strip()
            val = str(ch.get("value") or ch.get("id") or (f"choice-{idx}" if lbl else "")).strip()
            if lbl and val and val not in seen:
                seen.add(val)
                entry: dict[str, Any] = {"id": str(ch.get("id") or val), "label": lbl, "value": val}
                for extra in ("explain", "recommended", "consequence"):
                    if extra in ch and ch[extra] is not None:
                        entry[extra] = ch[extra]
                out.append(entry)
        elif isinstance(ch, str) and ch.strip():
            s = ch.strip()
            if s not in seen:
                seen.add(s)
                out.append({"id": s, "label": s, "value": s})
    return out


def enrich_card_active_run(card: Mapping[str, Any], runs_raw: Any) -> dict[str, Any]:
    """Backfill ``current_run_started_at`` / ``last_heartbeat_at`` from the active ``runs`` row if omitted."""
    out = dict(card)
    if out.get("status") != "running" or not isinstance(runs_raw, list) or not runs_raw:
        return out
    target_id = str(out.get("current_run_id") or "").strip()
    active = None
    if target_id:
        active = next((r for r in runs_raw if isinstance(r, Mapping) and str(r.get("id") or "") == target_id), None)
    if active is None:
        active = next((r for r in runs_raw if isinstance(r, Mapping) and r.get("status") == "running"), None)
    if isinstance(active, Mapping):
        if not out.get("current_run_started_at") and active.get("started_at"):
            out["current_run_started_at"] = active.get("started_at")
        if active.get("last_heartbeat_at"):
            out["last_heartbeat_at"] = active.get("last_heartbeat_at")
    return out


def _requirement_label(name: str) -> str:
    """Worker registrations name configured tools ``capability:<tool>`` (not bare tool names)."""
    return name if ":" in name else f"capability:{name}"


def _requirements_payload(runs_on: Any, requires: Any) -> tuple[list[str], dict[str, Any]]:
    """Aurora admits one capability subset; retain the two input meanings in metadata."""
    placement = _parse_caps_arg(runs_on)
    tools = _parse_caps_arg(requires)
    caps = list(dict.fromkeys([*placement, *map(_requirement_label, tools)]))
    return caps, {"runs_on": placement, "requires": tools}


def _card_requirements(card: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    caps = list(card.get("required_capabilities") or ())
    meta = card.get("metadata") or {}
    stored = meta.get("kanban_requirements") if isinstance(meta, Mapping) else None
    if not isinstance(stored, Mapping):
        # Legacy/native cards have no provenance: do not claim that placement was a tool requirement.
        return caps, []
    tools = [r for r in _parse_caps_arg(stored.get("requires")) if _requirement_label(r) in caps]
    tool_labels = set(map(_requirement_label, tools))
    explicit_placement = _parse_caps_arg(stored.get("runs_on"))
    return [c for c in caps if c not in tool_labels or c in explicit_placement], tools


def translate_card(
    card: Mapping[str, Any],
    *,
    now_s: int | None = None,
    preview_chars: int = _CARD_SUMMARY_PREVIEW_CHARS,
) -> dict[str, Any]:
    """Translate one Aurora ``/v1/cards`` record into the Desktop Kanban board card shape."""
    now = int(time.time()) if now_s is None else int(now_s)
    created_s = _parse_iso_epoch_s(card.get("created_at"))
    started_s = _parse_iso_epoch_s(card.get("started_at"))
    current_run_started_s = _parse_iso_epoch_s(card.get("current_run_started_at"))
    last_heartbeat_s = _parse_iso_epoch_s(card.get("last_heartbeat_at"))
    updated_s = _parse_iso_epoch_s(card.get("updated_at"))
    completed_s = _parse_iso_epoch_s(card.get("completed_at"))
    lease_expires_ms = _parse_iso_epoch_ms(card.get("lease_expires_at"))
    body_full = str(card.get("body") or "")
    body_truncated = False
    body_out = body_full
    if preview_chars > 0 and len(body_full) > preview_chars:
        body_out = body_full[:preview_chars]
        body_truncated = True

    meta = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
    lane = str(card.get("lane") or "default")
    tenant = card.get("tenant") or lane
    caps = list(card.get("required_capabilities") or ())
    placement, requirements = _card_requirements(card)
    blocking_q = card.get("blocking_question")
    blocking_choices = card.get("blocking_choices")
    stored_hr = _parse_human_request_arg(meta.get("human_request"))
    human_request = None
    if stored_hr is not None and (card.get("status") in ("blocked", "triage") or card.get("red")):
        human_request = dict(stored_hr)
        if not human_request.get("choices") and blocking_choices:
            human_request["choices"] = list(blocking_choices)
        if not human_request.get("question") and blocking_q:
            human_request["question"] = blocking_q
        human_request.setdefault("kind", card.get("block_kind") or "human")
    elif blocking_q or card.get("red"):
        human_request = {
            "question": blocking_q or card.get("last_error") or f"Card {card.get('id')} needs input",
            "choices": list(blocking_choices or ()),
            "kind": card.get("block_kind") or "human",
        }

    result_text = card.get("result")
    latest_summary = (
        str(result_text)[:preview_chars]
        if isinstance(result_text, str) and result_text
        else (str(card.get("last_error"))[:preview_chars] if card.get("last_error") else None)
    )
    unmet_deps = int(card.get("unmet_dependencies") or 0)
    owning_sid = card.get("owning_session_id") or None

    translated: dict[str, Any] = {
        "id": str(card["id"]),
        "title": str(card.get("title") or ""),
        "body": body_out,
        "status": str(card.get("status") or "todo"),
        "priority": int(card.get("priority") or 0),
        "assignee": card.get("assignee") or None,
        "lane": lane,
        "tenant": tenant,
        "project_id": card.get("project_id") or None,
        "created_by": card.get("created_by") or "user",
        "human_approved": bool(card.get("human_approved", True)),
        "created_at": created_s,
        "started_at": started_s,
        "completed_at": completed_s,
        "updated_at": updated_s,
        "activity_at": (
            last_heartbeat_s
            if last_heartbeat_s is not None and card.get("status") == "running"
            else (
                max((s for s in (current_run_started_s, updated_s) if s is not None), default=None)
                if card.get("status") == "running"
                else updated_s
            )
        ),
        "workspace_kind": card.get("workspace_kind") or "scratch",
        "branch_name": card.get("branch_name") or None,
        "skills": list(card.get("skills") or ()),
        "runs_on": placement,
        "requires": requirements,
        "required_capabilities": caps,
        "model_tier": card.get("model_tier") or None,
        "model_override": card.get("model_override") or None,
        "provider_override": card.get("provider_override") or None,
        "reasoning_effort": card.get("reasoning_effort") or None,
        "max_runtime_seconds": int(card.get("max_runtime_seconds") or 2700),
        "max_retries": int(card.get("max_retries") or 2),
        "consecutive_failures": int(card.get("consecutive_failures") or 0),
        "last_failure_error": card.get("last_error") or None,
        "result": result_text,
        "session_id": owning_sid,
        "managing_session_id": owning_sid,
        "block_kind": card.get("block_kind") or None,
        "human_request": human_request,
        "red": bool(card.get("red", False)),
        "lease_holder": card.get("lease_owner") or None,
        "lease_expires": lease_expires_ms,
        "claim_expires": lease_expires_ms,
        "current_run_id": card.get("current_run_id") or None,
        "current_run_started_at": (
            (current_run_started_s if current_run_started_s is not None else started_s)
            if card.get("status") == "running"
            else None
        ),
        "run_machine": card.get("lease_owner") or card.get("assigned_worker") or None,
        "run_model": card.get("model_override") or card.get("model_tier") or None,
        "latest_summary": latest_summary,
        "link_counts": {"parents": unmet_deps, "children": 0},
        "unmet_dependencies": unmet_deps,
        "queue_reason": (
            card.get("queue_reason")
            or (card.get("admission_hold").get("summary") if isinstance(card.get("admission_hold"), Mapping) else None)
            or None
        ),
        "comment_count": int(meta.get("comment_count") or 0),
        "progress": None,
        "age": _card_age(created_s, started_s, completed_s, now),
        "diagnostics": [],
        "available_actions": list(card.get("available_actions") or ()),
        "metadata": meta,
    }
    from hermes_cli.kanban_open_asks import board_needs_you

    # Aurora's own attention semantics (``_is_human_ask_card``: red / needs_input asks, non-human kinds and unmet
    # dependencies excluded) also count: a red ask carrying only ``blocking_question`` has no validated stored
    # ``human_request`` for the shared legacy predicate, but it is the ask the session panel shows.
    needs_you_view = (
        {**translated, "waits": card["waits"]} if isinstance(card.get("waits"), list) else translated
    )
    translated["needs_you"] = board_needs_you(needs_you_view) or (
        card.get("status") in ("blocked", "triage") and _is_human_ask_card(card)
    )
    if body_truncated:
        translated["body_truncated"] = True
    if isinstance(card.get("admission_hold"), Mapping):
        translated["admission_hold"] = dict(card["admission_hold"])
    return translated


# --- High-level Stage B facade helpers ---------------------------------------


def perform_card_action(
    card_id: str,
    action: str,
    *,
    actor: str = "user",
    note: str | None = None,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    return cli.card_action(card_id, action, actor=actor, note=note)


def get_card_detail(
    card_id: str,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Translate ``GET /v1/cards/{id}`` into Desktop ``GET /api/plugins/kanban/tasks/{id}`` shape."""
    cli = client or AuroraKanbanClient()
    raw = cli.get_card(card_id)
    card = raw.get("card") or {}
    runs_raw = raw.get("runs") or []
    comments_raw = raw.get("comments") or []
    deps = list(raw.get("dependencies") or ())
    task_d = translate_card(enrich_card_active_run(card, runs_raw))
    runs_out = [
        {
            "id": str(r.get("id") or ""),
            "task_id": card_id,
            "worker_id": r.get("worker_id"),
            "status": r.get("status"),
            "outcome": r.get("outcome"),
            "model_used": r.get("model_used"),
            "provider_used": r.get("provider_used"),
            "summary": r.get("summary"),
            "error": r.get("error"),
            "started_at": _parse_iso_epoch_s(r.get("started_at")),
            "ended_at": _parse_iso_epoch_s(r.get("ended_at")),
            "last_heartbeat_at": _parse_iso_epoch_s(r.get("last_heartbeat_at")),
        }
        for r in runs_raw
    ]
    comments_out = [
        {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or "user",
            "body": c.get("body") or "",
            "created_at": _parse_iso_epoch_s(c.get("created_at")),
        }
        for c in comments_raw
    ]
    detail_out: dict[str, Any] = {
        "task": task_d,
        "runs": runs_out,
        "comments": comments_out,
        "events": [],
        "parents": [{"id": d} for d in deps],
        "children": [],
        "attachments": [],
        "source": "aurora",
    }
    if task_d.get("queue_reason"):
        detail_out["queue_note"] = task_d["queue_reason"]
    return detail_out


def _resolve_create_owning_session(
    explicit_sid: Any,
    *,
    default_tid: str = "",
    src_env: Mapping[str, str] | None = None,
    client: Any = None,
) -> str | None:
    """Resolve an owning session for a newly created card.

    Order:
      1. Explicit ``session_id`` argument.
      2. Active parent card's ``owning_session_id`` (when a worker spawns a child/continuation),
         skipping synthetic or fallback inbox owners (``needs_you_inbox``, ``kanban_owner_*``,
         ``project_inbox_*``). Inside a worker (``default_tid`` non-empty), never falls back to
         ``HERMES_SESSION_ID`` because that holds the worker's own ephemeral ``oneshot`` run ID.
      3. Request-scoped ``HERMES_SESSION_ID`` (context var, then env) for non-worker callers.
    Server-side ``POST /v1/cards`` inherits from ``depends_on`` or infers a
    ``project_inbox_*`` fallback (with ``owning_session_inferred=True``) if this
    returns ``None``.
    """
    if isinstance(explicit_sid, str) and explicit_sid.strip():
        return explicit_sid.strip()
    if default_tid:
        if client is not None:
            try:
                raw = client.get_card(default_tid)
                parent_card = raw.get("card") if isinstance(raw, Mapping) and isinstance(raw.get("card"), Mapping) else raw
                parent_sid = parent_card.get("owning_session_id") if isinstance(parent_card, Mapping) else None
                if (
                    isinstance(parent_sid, str)
                    and parent_sid.strip()
                    and parent_sid.strip() != "needs_you_inbox"
                    and not parent_sid.strip().startswith("kanban_owner_")
                    and not parent_sid.strip().startswith("project_inbox_")
                ):
                    return parent_sid.strip()
            except (AuroraKanbanError, ControlPlaneError, OSError, ValueError, TypeError, AttributeError):
                _log.debug("aurora_kanban: parent card %s owning session lookup failed", default_tid, exc_info=True)
        return None
    try:
        from gateway.session_context import get_session_env

        ctx_sid = get_session_env("HERMES_SESSION_ID", "")
        if isinstance(ctx_sid, str) and ctx_sid.strip():
            return ctx_sid.strip()
    except (ImportError, LookupError, RuntimeError, TypeError, ValueError):
        _log.debug("aurora_kanban: session_context HERMES_SESSION_ID lookup unavailable", exc_info=True)
    env = os.environ if src_env is None else src_env
    env_sid = str(env.get("HERMES_SESSION_ID") or "").strip()
    return env_sid or None


def create_card_from_fields(
    *,
    title: str,
    body: str = "",
    lane: str = "default",
    status: str = "ready",
    priority: int = 0,
    created_by: str = "user",
    assignee: str | None = None,
    required_capabilities: list[str] | tuple[str, ...] | None = None,
    runs_on: list[str] | tuple[str, ...] | None = None,
    requires: list[str] | tuple[str, ...] | None = None,
    skills: list[str] | tuple[str, ...] | None = None,
    model_override: str | None = None,
    provider_override: str | None = None,
    reasoning_effort: str | None = None,
    workspace_kind: str = "scratch",
    branch_name: str | None = None,
    owning_session_id: str | None = None,
    depends_on: list[str] | None = None,
    idempotency_key: str | None = None,
    block_kind: str | None = None,
    blocking_question: str | None = None,
    blocking_choices: list[dict[str, Any]] | None = None,
    human_request: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    extra_fields: Mapping[str, Any] | None = None,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Create a live Aurora-native card via ``POST /v1/cards`` and return Desktop-translated ``task``.

    ``extra_fields`` carries optional ``POST /v1/cards`` columns (``tenant``, ``project_id``,
    ``completion_contract``, ``max_runtime_seconds``); ``None``/empty values are omitted."""
    cli = client or AuroraKanbanClient()
    meta = dict(metadata or {})
    meta.setdefault("aurora_native", True)
    caps = list(required_capabilities or ())
    if runs_on is not None or requires is not None:
        caps, requirement_meta = _requirements_payload([*caps, *(runs_on or ())], requires)
        meta["kanban_requirements"] = requirement_meta
    if isinstance(human_request, Mapping) and human_request:
        meta["human_request"] = dict(human_request)
    payload: dict[str, Any] = {
        "title": title.strip(),
        "body": body or "",
        "lane": (lane or "default").strip() or "default",
        "status": status or "ready",
        "priority": int(priority or 0),
        "created_by": created_by or "user",
        "human_approved": True,
        "assignee": assignee,
        "required_capabilities": caps,
        "skills": list(skills or ()),
        "model_override": model_override,
        "provider_override": provider_override,
        "reasoning_effort": reasoning_effort,
        "workspace_kind": workspace_kind or "scratch",
        "branch_name": branch_name,
        "depends_on": list(depends_on or ()),
        "idempotency_key": idempotency_key,
        "metadata": meta,
    }
    if owning_session_id is not None:
        payload["owning_session_id"] = owning_session_id
    if block_kind is not None:
        payload["block_kind"] = block_kind
    if blocking_question is not None:
        payload["blocking_question"] = blocking_question
    if blocking_choices:
        payload["blocking_choices"] = list(blocking_choices)
    if isinstance(human_request, Mapping) and human_request:
        payload["human_request"] = dict(human_request)
    for key, value in (extra_fields or {}).items():
        if value not in (None, "") and key not in payload:
            payload[key] = value
    resp = cli.create_card(payload)
    card = resp.get("card") or resp.get("task") or {}
    return {
        "created": bool(resp.get("created", True)),
        "source": "aurora",
        "card": card,
        "task": translate_card(card) if card else None,
    }


def post_card_comment(
    card_id: str,
    body: str,
    *,
    author: str = "user",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    cli = client or AuroraKanbanClient()
    resp = cli.add_comment(card_id, body, author=author)
    c = resp.get("comment") or {}
    return {
        "source": "aurora",
        "comment": {
            "id": c.get("id"),
            "task_id": card_id,
            "author": c.get("author") or author,
            "body": c.get("body") or body,
            "created_at": _parse_iso_epoch_s(c.get("created_at")),
        },
    }


def _patch_requirements(
    cli: AuroraKanbanClient, card_id: str, fields: Mapping[str, Any], body: dict[str, Any],
) -> None:
    """Merge a partial compatibility edit under the server's existing version fence."""
    aliases = {k for k in ("runs_on", "requires") if fields.get(k) is not None}
    if not aliases and fields.get("required_capabilities") is None:
        return
    placement, requirements = [], []
    if aliases:
        current = cli.get_card(card_id)["card"]
        placement, requirements = _card_requirements(current)
        body["expected_version"] = current["version"]
    if fields.get("required_capabilities") is not None:
        placement = _parse_caps_arg(fields["required_capabilities"])
        requirements = []
    if "runs_on" in aliases:
        placement = _parse_caps_arg(fields["runs_on"])
    if "requires" in aliases:
        requirements = _parse_caps_arg(fields["requires"])
    caps, stamp = _requirements_payload(placement, requirements)
    body["required_capabilities"] = caps
    body["metadata"] = {**(body.get("metadata") or {}), "kanban_requirements": stamp}


def patch_card(
    card_id: str,
    fields: Mapping[str, Any],
    *,
    actor: str = "user",
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Translate Desktop/CLI/tool card field updates into ``PATCH /v1/cards/{id}``."""
    cli = client or AuroraKanbanClient()
    body: dict[str, Any] = {"actor": actor}
    field_map = {
        "title": "title",
        "body": "body",
        "lane": "lane",
        "tenant": "tenant",
        "project_id": "project_id",
        "status": "status",
        "priority": "priority",
        "assignee": "assignee",
        "human_approved": "human_approved",
        "required_capabilities": "required_capabilities",
        "skills": "skills",
        "model_tier": "model_tier",
        "model_override": "model_override",
        "provider_override": "provider_override",
        "reasoning_effort": "reasoning_effort",
        "workspace_kind": "workspace_kind",
        "branch_name": "branch_name",
        "completion_contract": "completion_contract",
        "block_kind": "block_kind",
        "blocking_question": "blocking_question",
        "blocking_choices": "blocking_choices",
        "result": "result",
        "metadata": "metadata",
        # Worker lease fence: Aurora refuses the write unless this run still holds the card.
        "expected_run_id": "expected_run_id",
        "lease_token": "lease_token",
    }
    for src_k, dst_k in field_map.items():
        if src_k in fields and fields[src_k] is not None:
            val = fields[src_k]
            if dst_k == "blocking_question" and isinstance(val, dict):
                val = val.get("action") or val.get("question") or json.dumps(val)
            body[dst_k] = val
    _patch_requirements(cli, card_id, fields, body)
    if "human_request" in fields and fields["human_request"] is not None:
        hr_dict = _parse_human_request_arg(fields["human_request"])
        if hr_dict is not None:
            body["human_request"] = hr_dict
            if "blocking_question" not in body:
                q_fallback = str(hr_dict.get("action") or hr_dict.get("question") or "").strip()
                if q_fallback:
                    body["blocking_question"] = q_fallback
            if "blocking_choices" not in body:
                hr_choices = _extract_choices_from_hr(None, hr_dict)
                if hr_choices:
                    body["blocking_choices"] = hr_choices
        elif isinstance(fields["human_request"], str) and fields["human_request"].strip() and "blocking_question" not in body:
            body["blocking_question"] = fields["human_request"].strip()
    resp = cli.update_card(card_id, body)
    card = resp.get("card") or {}
    return {
        "ok": True,
        "source": "aurora",
        "card": card,
        "task": translate_card(card) if card else None,
        "unblocked_parents": resp.get("unblocked_parents") or [],
    }


def link_cards(
    parent_id: str,
    child_id: str,
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Link Hermes ``parent_id`` (prerequisite) -> ``child_id`` (dependent) in Aurora.

    Aurora ``card_dependencies(parent_id=dependent, child_id=prerequisite)`` uses the inverse
    column naming from SQLite ``task_links(parent_id=prerequisite, child_id=dependent)``, so we
    register ``parent_id`` as a prerequisite (``child_id``) of ``child_id`` (the waiting card).
    """
    cli = client or AuroraKanbanClient()
    resp = cli.add_dependency(child_id, parent_id)
    return {"ok": True, "source": "aurora", "parent_id": parent_id, "child_id": child_id, "card": resp.get("card")}


def unlink_cards(
    parent_id: str,
    child_id: str,
    *,
    client: AuroraKanbanClient | None = None,
) -> dict[str, Any]:
    """Remove Hermes ``parent_id`` (prerequisite) -> ``child_id`` (dependent) link in Aurora."""
    cli = client or AuroraKanbanClient()
    resp = cli.remove_dependency(child_id, parent_id)
    return {"ok": True, "source": "aurora", "parent_id": parent_id, "child_id": child_id, "removed": True, "card": resp.get("card")}


_AWAITING_KINDS = ("card", "ci", "deploy", "external", "clock", "human", "resource", "chat")


def _normalize_awaiting(raw: Any, why: Any = None) -> dict[str, Any] | None:
    """Parse ``--awaiting KIND:REF|JSON`` / tool ``awaiting`` (shape only) and fold ``awaiting_why`` into it."""
    value = raw
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{"):
            try:
                value = json.loads(stripped)
            except ValueError as exc:
                raise AuroraKanbanError(None, f"invalid awaiting: invalid_awaiting: awaiting is not valid JSON: {exc}") from exc
        else:
            kind_s, _, ref_s = stripped.partition(":")
            value = {"kind": kind_s, "ref": ref_s}
    if not isinstance(value, Mapping):
        raise AuroraKanbanError(None, "invalid awaiting: invalid_awaiting: awaiting must be an object {kind, ref, why}")
    kind = str(value.get("kind") or "").strip().lower()
    if kind not in _AWAITING_KINDS:
        raise AuroraKanbanError(
            None,
            f"invalid awaiting: invalid_awaiting: awaiting.kind must be one of {list(_AWAITING_KINDS)} (got {kind!r})",
        )
    awaiting: dict[str, Any] = {"kind": kind}
    if value.get("auto_card_probe") is True:
        awaiting["auto_card_probe"] = True
    for key in ("ref", "why", "gateway", "board"):
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise AuroraKanbanError(None, f"invalid awaiting: invalid_awaiting: awaiting.{key} must be a string")
        if item and item.strip():
            awaiting[key] = item.strip()[:600]
    if kind == "card" and ":" in awaiting.get("ref", "") and "gateway" not in awaiting:
        gw, _, tid = awaiting["ref"].rpartition(":")
        awaiting["gateway"], awaiting["ref"] = gw, tid
    if awaiting.get("gateway") == "local":
        awaiting.pop("gateway", None)
    text = str(why or "").strip()
    if text:
        awaiting["why"] = text[:600]
    return awaiting


def _build_schedule_metadata(
    *,
    reason: str = "",
    wake_check: str = "",
    wake_every: Any = None,
    until: str = "",
    awaiting: Mapping[str, Any] | None = None,
    raw_awaiting: Any = None,
    wait: Any = None,
    awaiting_why: Any = None,
    check_every: Any = None,
    clock_only: bool = False,
    env: Mapping[str, str] | None = None,
    tid: str = "",
) -> dict[str, Any]:
    """Build structured Aurora schedule metadata with strict write-time wait validation.

    ``wake_check`` is stored verbatim as an opaque poll command and is never regex-parsed.
    """
    from hermes_cli.aurora_structural import (
        CARD_WAIT_KINDS,
        clean_wake_check,
        normalize_and_validate_wait,
        project_cp_schedule_wait,
        reject_ephemeral_wake_check,
    )

    resolved_until = str(until or "").strip()
    if not resolved_until and reason:
        m_su = _SCHEDULED_UNTIL_RE.search(reason)
        if m_su:
            date_s, hhmm_s, sec_s, tz_s = m_su.group(1), m_su.group(2), m_su.group(3) or "00", m_su.group(4) or "Z"
            resolved_until = f"{date_s}T{hhmm_s}:{sec_s}{tz_s}"

    eff_wc = clean_wake_check(wake_check)
    if eff_wc:
        reject_ephemeral_wake_check(eff_wc, env=env)
    normalized_wait = normalize_and_validate_wait(
        raw_wait=wait,
        raw_awaiting=raw_awaiting,
        normalized_awaiting=awaiting,
        wake_check=eff_wc,
        until=resolved_until,
        clock_only=clock_only,
        env=env,
    )
    cp_wait = project_cp_schedule_wait(
        normalized_wait,
        eff_wc=eff_wc,
        clock_only=clock_only,
        tid=tid,
    )

    meta: dict[str, Any] = {"wait": cp_wait}
    if awaiting:
        meta["awaiting"] = dict(awaiting)
    why = str(awaiting_why or "").strip()
    if why:
        meta["awaiting_why"] = why[:600]
    if check_every is not None:
        try:
            meta["check_every"] = int(check_every)
        except (TypeError, ValueError):
            pass
    if clock_only:
        meta["clock_only"] = True
    if reason:
        meta["schedule_reason"] = reason
    if eff_wc:
        meta["wake_check"] = eff_wc
    if cp_wait["kind"] in CARD_WAIT_KINDS and cp_wait.get("target_card_id"):
        woc: dict[str, Any] = {"card_id": cp_wait["target_card_id"]}
        if cp_wait.get("until_statuses"):
            woc["until_statuses"] = list(cp_wait["until_statuses"])
        if cp_wait.get("from_statuses"):
            woc["from_statuses"] = list(cp_wait["from_statuses"])
        meta["wake_on_card"] = woc
    if wake_every is not None:
        try:
            meta["wake_every_seconds"] = max(30, int(wake_every))
        except (TypeError, ValueError):
            pass
    if resolved_until:
        meta["scheduled_until"] = resolved_until
    return meta


def _parse_caps_arg(raw: Any) -> list[str]:
    caps: list[str] = []
    if isinstance(raw, str):
        caps = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            caps.extend(x.strip() for x in str(item).split(",") if x.strip())
    return list(dict.fromkeys(caps))


def _card_board_slug(card: Mapping[str, Any]) -> str:
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    return str(meta.get("board") or "default").strip() or "default"


def _card_linked_sessions(card: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    sid = card.get("owning_session_id")
    if isinstance(sid, str) and sid.strip():
        out.append(sid.strip())
    meta = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    for key in ("creator_chats", "linked_sessions"):
        raw = meta.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, Mapping):
                    cs = item.get("chat_session") or item.get("session_id")
                    if isinstance(cs, str) and cs.strip():
                        out.append(cs.strip())
    return list(dict.fromkeys(out))


def _is_human_ask_card(card: Mapping[str, Any]) -> bool:
    st = str(card.get("status") or "")
    if st in TERMINAL_STATUSES:
        return False
    bk = str(card.get("block_kind") or "").strip().lower()
    if bk in _NONHUMAN_BLOCK_KINDS or int(card.get("unmet_dependencies") or 0) > 0:
        return False
    if "red" in card and card.get("red") is False:
        return False
    return bool(card.get("red")) or (st == "blocked" and bk in ("", "human", "needs_input"))


def classify_aurora_card(card: Mapping[str, Any]) -> str:
    """Canonical Aurora card bucket shared by sidebar, panel, and fleet views.

    Returns one of: ``terminal``, ``human_blocked``, ``running``, ``queued``, ``parked``.
    Defaults unknown non-running statuses to ``parked`` so they never inflate Running.
    """
    st = str(card.get("status") or "")
    if st in TERMINAL_STATUSES:
        return "terminal"
    if _is_human_ask_card(card):
        return "human_blocked"
    if st == "running":
        return "running"
    if st == "ready" and int(card.get("unmet_dependencies") or 0) == 0:
        return "queued"
    return "parked"


def list_all_open_cards(
    cli: AuroraKanbanClient,
    *,
    page_size: int = 500,
    max_pages: int = 20,
) -> list[dict[str, Any]]:
    """Fetch all non-terminal Aurora cards across pages (avoiding silent limit=500 truncation)."""
    clamped_page = max(1, min(int(page_size), 500))
    first = cli.list_cards(include_terminal=False, limit=clamped_page)
    if len(first) < clamped_page:
        return first
    out: list[dict[str, Any]] = list(first)
    seen: set[str] = {str(c.get("id") or "") for c in first if c.get("id")}
    offset = clamped_page
    for _ in range(max(0, int(max_pages) - 1)):
        try:
            page = cli.list_cards(include_terminal=False, limit=clamped_page, offset=offset)
        except TypeError:
            # Test fakes or legacy adapters that do not accept ``offset``.
            break
        if not page:
            return out
        added = 0
        for c in page:
            cid = str(c.get("id") or "")
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            out.append(c)
            added += 1
        if len(page) < clamped_page or added == 0:
            return out
        offset += clamped_page
    _log.warning(
        "aurora_kanban: open cards reached pagination cap (%d pages * %d = %d cards); results may be truncated",
        max_pages,
        clamped_page,
        len(out),
    )
    return out


def _cached_open_cards(cli: AuroraKanbanClient) -> list[dict[str, Any]]:
    global _OPEN_CARDS_CACHE
    now = time.monotonic()
    if _OPEN_CARDS_CACHE is not None and (now - _OPEN_CARDS_CACHE[0]) < _OPEN_CARDS_CACHE_TTL_S:
        return _OPEN_CARDS_CACHE[1]
    cards = list_all_open_cards(cli)
    _OPEN_CARDS_CACHE = (now, cards)
    return cards


# --- Backward-compatible re-exports from topical sibling modules -------------

from hermes_cli.aurora_kanban_dispatch import (
    COMPLETION_MARK,
    completion_digest,
    try_cli_dispatch,
    try_tool_dispatch,
)
from hermes_cli.aurora_kanban_fleet import (
    _worker_load,
    build_fleet_gateway_section,
    get_fleet,
    get_governors_config,
    get_lanes_held,
    get_lanes_view,
    translate_fleet,
    translate_fleet_gateways,
    update_lane_from_plugin,
)
from hermes_cli.aurora_kanban_panel import (
    _aurora_delivery_wait,
    _aurora_panel_human_request,
    _aurora_scheduled_until,
    _aurora_wait_for_panel,
    _aurora_wait_history_samples,
    _aurora_waited_since,
    _enrich_panel_task,
    _panel_parent_ref,
    session_card_detail_for_panel,
    session_tasks_for_panel,
)
from hermes_cli.aurora_kanban_sidebar import (
    _CARD_ONLY_STUCK_REASONS,
    _NON_RETAINED_CARD_STUCK_REASONS,
    _is_card_ask_item,
    _is_explicit_card_ask_item,
    _reconcile_stale_card_stuck_outcome,
    _resolve_gateway_profile,
    annotate_kanban_activity_aurora,
)
