"""Unit tests for Aurora Sessions Cutover (hermes_cli/aurora_sessions.py, SessionDB write-through, and web_routers)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from hermes_cli import aurora_sessions
from hermes_cli.web_routers import profiles as profiles_router
from hermes_cli.web_routers import sessions as sessions_router
from hermes_state import SessionDB


class _FakeControlPlane:
    """In-memory mock of hermes-control-plane /v1/sessions* for fast deterministic tests."""

    def __init__(self, *, fail_reads: bool = False, fail_writes: bool = False) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.fail_reads = fail_reads
        self.fail_writes = fail_writes
        self._msg_seq = 0
        self._epoch_seq = 0
        self.epochs: dict[str, int] = {}
        self.receipts: dict[str, tuple[str, dict[str, Any]]] = {}
        self.admissions: dict[str, dict[str, Any]] = {}
        self.routing: dict[str, dict[str, str]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        self.requests.append((method, path, body))

        if method == "GET" and self.fail_reads:
            return httpx.Response(503, json={"detail": "aurora unavailable"})
        if method in ("PUT", "POST", "DELETE") and self.fail_writes:
            return httpx.Response(503, json={"detail": "aurora unavailable"})

        exact = {
            ("GET", "/v1/sessions"): self._handle_list_sessions,
            ("POST", "/v1/runtime/epochs"): self._handle_create_epoch,
            ("POST", "/v1/runtime/recover"): self._handle_recover_runtime,
            ("GET", "/v1/runtime/admissions"): self._handle_list_runtime_admissions,
            ("GET", "/v1/usage/totals"): self._handle_usage_totals,
            ("GET", "/v1/sessions/cwds"): self._handle_session_cwds,
            ("GET", "/v1/sessions/stats"): self._handle_session_stats,
            ("GET", "/v1/sessions/empty/count"): self._handle_empty_count,
            ("DELETE", "/v1/sessions/empty"): self._handle_delete_empty,
            ("GET", "/v1/gateway/peer"): self._handle_gateway_peer,
            ("GET", "/v1/gateway/routing"): self._handle_get_gateway_routing,
            ("PUT", "/v1/gateway/routing"): self._handle_put_gateway_routing,
            ("POST", "/v1/gateway/routing/replace"): self._handle_replace_gateway_routing,
            ("GET", "/v1/sessions/search"): self._handle_search_sessions,
        }.get((method, path))
        if exact is not None:
            return exact(request, body)

        if method == "PATCH" and path.startswith("/v1/admissions/"):
            return self._handle_patch_admission(path[len("/v1/admissions/") :], body)

        if path.startswith("/v1/sessions/"):
            return self._dispatch_session_route(method, path[len("/v1/sessions/") :], request, body)

        return httpx.Response(404, json={"detail": f"unhandled {method} {path}"})

    def _dispatch_session_route(
        self, method: str, rest: str, request: httpx.Request, body: Any,
    ) -> httpx.Response:
        subroutes = (
            ("POST", "/admissions/claim", self._handle_claim_admission),
            ("POST", "/usage", self._handle_post_usage),
            ("POST", "/outcome", self._handle_post_outcome),
            ("GET", "/outcome", self._handle_get_outcome),
            ("POST", "/mute", self._handle_post_mute),
            ("GET", "/timeline", self._handle_get_timeline),
            ("GET", "/events", self._handle_get_events),
            ("GET", "/latest-descendant", self._handle_latest_descendant),
            ("POST", "/mutate", self._handle_mutate_session),
            ("POST", "/admissions", self._handle_post_admission),
            ("GET", "/admissions", self._handle_get_session_admissions),
            ("POST", "/messages", self._handle_post_message),
            ("GET", "/messages", self._handle_get_messages),
        )
        for want_method, suffix, fn in subroutes:
            if method == want_method and rest.endswith(suffix):
                return fn(rest[: -len(suffix)], request, body)

        session_ops = {
            "PUT": self._handle_put_session,
            "GET": self._handle_get_session,
            "DELETE": self._handle_delete_session,
        }
        fn = session_ops.get(method)
        if fn is not None:
            return fn(rest, request, body)
        return httpx.Response(404, json={"detail": f"unhandled {method} /v1/sessions/{rest}"})

    def _handle_list_sessions(self, request: httpx.Request, _body: Any) -> httpx.Response:
        params = request.url.params
        archived = params.get("archived", "exclude")
        prof = params.get("profile_name")
        min_msgs = int(params.get("min_messages", "0"))
        excl = {s for s in (params.get("exclude_sources") or "").split(",") if s}
        parent_filter = params.get("parent_session_id")
        title_filter = params.get("title")
        rows = list(self.sessions.values())
        if archived == "exclude":
            rows = [r for r in rows if not r.get("archived")]
        elif archived == "only":
            rows = [r for r in rows if r.get("archived")]
        if prof and prof != "all":
            rows = [r for r in rows if r.get("profile_name") == prof]
        if excl:
            rows = [r for r in rows if r.get("source") not in excl]
        if parent_filter:
            rows = [r for r in rows if r.get("parent_session_id") == parent_filter]
        if title_filter:
            rows = [r for r in rows if r.get("title") == title_filter]
        if min_msgs > 0:
            rows = [r for r in rows if int(r.get("message_count", 0)) >= min_msgs]

        profile_totals: dict[str, int] = {}
        for r in rows:
            p = r.get("profile_name", "default")
            profile_totals[p] = profile_totals.get(p, 0) + 1

        order = params.get("order", "last_activity")
        sort_key = "started_at" if order == "created" else "last_activity_at"
        rows.sort(key=lambda r: (bool(r.get("pinned")), r.get(sort_key) or ""), reverse=True)
        offset = int(params.get("offset", "0"))
        limit = int(params.get("limit", "100"))
        return httpx.Response(
            200,
            json={
                "sessions": rows[offset : offset + limit],
                "total": len(rows),
                "profile_totals": profile_totals,
                "limit": limit,
                "offset": offset,
            },
        )

    def _handle_create_epoch(self, _request: httpx.Request, body: Any) -> httpx.Response:
        self._epoch_seq += 1
        prof = (body or {}).get("profile_name") or "default"
        self.epochs[prof] = self._epoch_seq
        return httpx.Response(201, json={"epoch": self._epoch_seq, "profile_name": prof})

    def _handle_recover_runtime(self, _request: httpx.Request, body: Any) -> httpx.Response:
        ep = int((body or {}).get("epoch") or 0)
        rec = 0
        for adm in self.admissions.values():
            if adm["status"] == "started" and adm["owner_epoch"] != ep:
                adm["status"] = "unknown"
                rec += 1
        return httpx.Response(200, json={"recovered": rec, "recovered_workers": 0})

    def _handle_list_runtime_admissions(self, request: httpx.Request, _body: Any) -> httpx.Response:
        prof = request.url.params.get("profile_name")
        statuses = {s for s in (request.url.params.get("statuses") or "").split(",") if s}
        rows = [
            adm for adm in self.admissions.values()
            if (not prof or prof == "all" or adm.get("profile_name", "default") == prof)
            and (not statuses or adm.get("status") in statuses)
        ]
        return httpx.Response(200, json={"admissions": rows})

    def _handle_usage_totals(self, _request: httpx.Request, _body: Any) -> httpx.Response:
        by_prof: dict[str, dict[str, float]] = {}
        for s in self.sessions.values():
            p = s.get("profile_name", "default")
            entry = by_prof.setdefault(p, {"tokens": 0, "cost_usd": 0.0})
            entry["tokens"] += int(s.get("input_tokens", 0)) + int(s.get("output_tokens", 0))
            entry["cost_usd"] += float(s.get("estimated_cost_usd", 0.0))
        return httpx.Response(200, json={
            "tokens": sum(v["tokens"] for v in by_prof.values()),
            "cost_usd": sum(v["cost_usd"] for v in by_prof.values()),
            "by_profile": by_prof,
        })

    def _handle_session_cwds(self, request: httpx.Request, _body: Any) -> httpx.Response:
        prof = request.url.params.get("profile_name")
        inc_arch = request.url.params.get("include_archived", "false").lower() == "true"
        agg: dict[str, dict[str, Any]] = {}
        for s in self.sessions.values():
            if prof and prof != "all" and s.get("profile_name") != prof:
                continue
            if not inc_arch and s.get("archived"):
                continue
            cwd = (s.get("cwd") or "").strip()
            if not cwd:
                continue
            ent = agg.setdefault(cwd, {"cwd": cwd, "sessions": 0, "last_active": 0.0})
            ent["sessions"] += 1
            ent["last_active"] = max(ent["last_active"], float(time.time()))
        return httpx.Response(200, json={"cwds": list(agg.values())})

    def _handle_session_stats(self, _request: httpx.Request, _body: Any) -> httpx.Response:
        rows = list(self.sessions.values())
        return httpx.Response(200, json={
            "total": len(rows),
            "active_store": sum(1 for r in rows if not r.get("archived")),
            "archived": sum(1 for r in rows if r.get("archived")),
            "messages": sum(len(v) for v in self.messages.values()),
            "by_source": {"desktop": len(rows)},
        })

    def _empty_session_ids(self) -> list[str]:
        return [
            s["id"] for s in self.sessions.values()
            if s.get("message_count", 0) == 0 and s.get("ended_at") and not s.get("archived")
        ]

    def _handle_empty_count(self, _request: httpx.Request, _body: Any) -> httpx.Response:
        return httpx.Response(200, json={"count": len(self._empty_session_ids())})

    def _handle_delete_empty(self, _request: httpx.Request, _body: Any) -> httpx.Response:
        empty = self._empty_session_ids()
        for eid in empty:
            self.sessions.pop(eid, None)
        return httpx.Response(200, json={"ok": True, "deleted": len(empty), "deleted_ids": empty})

    def _handle_gateway_peer(self, request: httpx.Request, _body: Any) -> httpx.Response:
        sk = request.url.params.get("session_key")
        found = next((s for s in self.sessions.values() if (s.get("metadata") or {}).get("session_key") == sk), None)
        return httpx.Response(200, json={"session": found})

    def _handle_get_gateway_routing(self, request: httpx.Request, _body: Any) -> httpx.Response:
        sc = request.url.params.get("scope", "")
        return httpx.Response(200, json={"scope": sc, "entries": dict(self.routing.get(sc, {}))})

    def _handle_put_gateway_routing(self, _request: httpx.Request, body: Any) -> httpx.Response:
        sc = (body or {}).get("scope", "")
        self.routing.setdefault(sc, {})[body["session_key"]] = body["entry_json"]
        return httpx.Response(200, json={"ok": True})

    def _handle_replace_gateway_routing(self, _request: httpx.Request, body: Any) -> httpx.Response:
        sc = (body or {}).get("scope", "")
        self.routing[sc] = dict((body or {}).get("entries") or {})
        return httpx.Response(200, json={"ok": True, "count": len(self.routing[sc])})

    def _handle_search_sessions(self, request: httpx.Request, _body: Any) -> httpx.Response:
        q = (request.url.params.get("q") or "").lower()
        results = [
            {**s, "session_id": s["id"], "lineage_root": s["id"], "snippet": s.get("preview", "")}
            for s in self.sessions.values()
            if q in (s.get("title") or "").lower() or q in s["id"].lower()
        ]
        return httpx.Response(200, json={"results": results})

    def _handle_patch_admission(self, aid: str, body: Any) -> httpx.Response:
        adm = self.admissions.get(aid)
        if adm is None:
            return httpx.Response(404, json={"detail": {"reason": "not_found"}})
        if body.get("expected_status") and adm["status"] != body["expected_status"]:
            return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
        if body.get("expected_generation") is not None and adm["generation"] != body["expected_generation"]:
            return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
        if body.get("status"):
            adm["status"] = body["status"]
        if body.get("outcome"):
            adm["outcome"] = body["outcome"]
        return httpx.Response(200, json={"admission": adm})

    def _handle_claim_admission(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": {"reason": "not_found"}})
        queued = [a for a in self.admissions.values() if a["session_id"] == sid and a["status"] == "queued"]
        if not queued:
            return httpx.Response(200, json={"admission": None})
        adm = queued[0]
        sess["runtime_generation"] = int(sess.get("runtime_generation", 0)) + 1
        adm["status"] = "started"
        adm["generation"] = sess["runtime_generation"]
        adm["owner_epoch"] = int((body or {}).get("epoch") or 0)
        return httpx.Response(200, json={"admission": adm})

    def _handle_post_usage(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        sess = self.sessions.setdefault(
            sid, _sample_cp_session(sid, profile_name=(body or {}).get("profile_name") or "default"),
        )
        if body.get("absolute"):
            sess["input_tokens"] = int(body.get("input_tokens") or 0)
            sess["output_tokens"] = int(body.get("output_tokens") or 0)
            sess["estimated_cost_usd"] = float(body.get("estimated_cost_usd") or 0.0)
        else:
            sess["input_tokens"] = int(sess.get("input_tokens") or 0) + int(body.get("input_tokens") or 0)
            sess["output_tokens"] = int(sess.get("output_tokens") or 0) + int(body.get("output_tokens") or 0)
            sess["estimated_cost_usd"] = (
                float(sess.get("estimated_cost_usd") or 0.0) + float(body.get("estimated_cost_usd") or 0.0)
            )
        return httpx.Response(200, json={
            "session_id": sid,
            "input_tokens": sess["input_tokens"],
            "output_tokens": sess["output_tokens"],
            "estimated_cost_usd": sess["estimated_cost_usd"],
            "metadata": sess.get("metadata") or {},
        })

    def _handle_post_outcome(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": "not found"})
        sess.setdefault("metadata", {})["outcome"] = body["outcome"]
        sess["outcome"] = body["outcome"]
        return httpx.Response(200, json={"session_id": sid, "outcome": body["outcome"]})

    def _handle_get_outcome(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={
            "session_id": sid,
            "outcome": (sess.get("metadata") or {}).get("outcome"),
            "muted": bool(sess.get("muted")),
        })

    def _handle_post_mute(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": "not found"})
        sess["muted"] = bool(body["muted"])
        outcome = {"kind": "muted", "source": "mute", "at": 1700000000.0} if sess["muted"] else None
        sess.setdefault("metadata", {})["outcome"] = outcome
        return httpx.Response(200, json={"ok": True, "session_id": sid, "muted": sess["muted"], "outcome": outcome})

    def _handle_get_timeline(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": "not found"})
        entries = [
            {"row_id": m["id"], "preview": m["content"] or "", "timestamp": 1700000000.0}
            for m in self.messages.get(sid, []) if m["role"] == "user"
        ]
        return httpx.Response(200, json={
            "session_id": sid,
            "entries": entries,
            "pagination": {
                "limit": 500, "after_row_id": 0, "returned": len(entries),
                "total": len(entries), "has_more": False, "next_cursor": None,
            },
        })

    def _handle_get_events(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={"session_id": sid, "events": []})

    def _handle_latest_descendant(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={
            "requested_session_id": sid, "session_id": sid, "path": [sid], "changed": False,
        })

    @staticmethod
    def _mutate_sidebar_fields(sess: dict[str, Any], pl: dict[str, Any]) -> dict[str, Any]:
        proj: dict[str, Any] = {}
        for k, v in pl.items():
            if k == "unread":
                sess["last_read_at"] = "1970-01-01T00:00:00+00:00" if v else "2026-11-30T08:00:00+00:00"
            else:
                sess[k] = v
            proj[k] = v
        return proj

    @staticmethod
    def _mutate_model(sess: dict[str, Any], pl: dict[str, Any]) -> dict[str, Any]:
        sess["model"] = pl["model"]
        return dict(pl)

    @staticmethod
    def _mutate_workspace(sess: dict[str, Any], pl: dict[str, Any]) -> dict[str, Any]:
        sess["cwd"] = pl["cwd"]
        return {"cwd": pl["cwd"]}

    @staticmethod
    def _mutate_reasoning(sess: dict[str, Any], pl: dict[str, Any]) -> dict[str, Any]:
        sess.setdefault("metadata", {})["reasoning_effort"] = pl["effort"]
        return {"effort": pl["effort"]}

    def _handle_mutate_session(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        prof = (body or {}).get("profile_name") or "default"
        ep = (body or {}).get("epoch")
        if ep is not None and self.epochs.get(prof) != ep:
            return httpx.Response(409, json={"detail": {"reason": "stale_epoch"}})
        rkey = f"{body['principal_id']}:{sid}:{body['request_id']}"
        digest = json.dumps(
            {
                "op": body["operation"],
                "payload": body["payload"],
                "rev": body["expected_revision"],
                "gen": body.get("expected_generation"),
            },
            sort_keys=True,
        )
        if rkey in self.receipts:
            old_digest, old_result = self.receipts[rkey]
            if old_digest != digest:
                return httpx.Response(409, json={"detail": {"reason": "admission_conflict"}})
            return httpx.Response(200, json=old_result)
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": {"reason": "not_found"}})
        cur_rev = int(sess.get("runtime_revision", 0))
        cur_gen = int(sess.get("runtime_generation", 0))
        if cur_rev != body["expected_revision"]:
            return httpx.Response(409, json={"detail": {"reason": "revision_conflict", "current_revision": cur_rev}})
        if body.get("expected_generation") is not None and cur_gen != body["expected_generation"]:
            return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
        op, pl = body["operation"], body["payload"]
        new_rev = cur_rev + 1
        if op == "delete":
            self.sessions.pop(sid, None)
            self.messages.pop(sid, None)
            proj = {"deleted": True, "deleted_ids": [sid]}
        else:
            op_handlers = {
                "archive": self._mutate_sidebar_fields,
                "rename": self._mutate_sidebar_fields,
                "sidebar": self._mutate_sidebar_fields,
                "model": self._mutate_model,
                "workspace": self._mutate_workspace,
                "reasoning": self._mutate_reasoning,
            }
            applier = op_handlers.get(op)
            proj = applier(sess, pl) if applier is not None else {}
            sess["runtime_revision"] = new_rev
        res = {
            "session_id": sid, "revision": new_rev,
            "execution_generation": cur_gen, "operation": op, **proj,
        }
        self.receipts[rkey] = (digest, res)
        return httpx.Response(200, json=res)

    def _handle_post_admission(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": {"reason": "not_found"}})
        adm_id = (body or {}).get("admission_id") or f"adm_{len(self.admissions) + 1}"
        adm = {
            "admission_id": adm_id,
            "profile_name": (body or {}).get("profile_name") or "default",
            "session_id": sid,
            "target_session_id": sid,
            "principal_id": (body or {}).get("principal_id"),
            "status": "queued",
            "intent": (body or {}).get("intent", "queue"),
            "payload": (body or {}).get("payload") or {},
            "owner_epoch": int((body or {}).get("epoch") or 0),
            "revision": int(self.sessions[sid].get("runtime_revision", 0)),
            "generation": int(self.sessions[sid].get("runtime_generation", 0)),
        }
        self.admissions[adm_id] = adm
        return httpx.Response(201, json={"admission": adm, "replayed": False})

    def _handle_get_session_admissions(self, sid: str, request: httpx.Request, _body: Any) -> httpx.Response:
        pending_only = request.url.params.get("pending_only", "true") == "true"
        rows = [
            a for a in self.admissions.values()
            if a["session_id"] == sid and (not pending_only or a["status"] in ("queued", "started", "unknown"))
        ]
        return httpx.Response(200, json={"session_id": sid, "admissions": rows})

    def _handle_post_message(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        if sid not in self.sessions and body and body.get("auto_create_session"):
            self.sessions[sid] = _sample_cp_session(sid, profile_name=body.get("profile_name") or "default")
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": "not found"})
        self._msg_seq += 1
        msg = {
            "id": self._msg_seq,
            "message_uid": body.get("message_uid") or f"u_{self._msg_seq}",
            "session_id": sid,
            "role": body["role"],
            "channel": body.get("channel", "chat"),
            "content": body.get("content"),
            "tool_name": body.get("tool_name"),
            "tool_call_id": body.get("tool_call_id"),
            "tool_calls": body.get("tool_calls"),
            "attachments": body.get("attachments") or [],
            "token_count": body.get("token_count"),
            "finish_reason": body.get("finish_reason"),
            "created_at": "2026-11-30T08:00:00+00:00",
            "metadata": body.get("metadata") or {},
        }
        self.messages.setdefault(sid, []).append(msg)
        self.sessions[sid]["message_count"] = len(self.messages[sid])
        return httpx.Response(201, json={"deduplicated": False, "offloaded_blobs": 0, "message": msg})

    def _handle_get_messages(self, sid: str, request: httpx.Request, _body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(200, json={"session_id": sid, "session_found": False, "messages": []})
        msgs = list(self.messages.get(sid, []))
        params = request.url.params
        after_id_raw = params.get("after_id")
        limit = int(params.get("limit", "200"))
        if after_id_raw is not None:
            after_id = int(after_id_raw)
            anchor_found = after_id == 0 or any(m["id"] == after_id for m in msgs)
            newer = [m for m in msgs if m["id"] > after_id]
            return httpx.Response(200, json={
                "session_id": sid, "session_found": True, "messages": newer[:limit],
                "anchor_found": anchor_found, "has_more": len(newer) > limit,
            })
        order = params.get("order", "oldest")
        offset = int(params.get("offset", "0"))
        if order == "latest":
            page = list(reversed(list(reversed(msgs))[offset : offset + limit]))
        else:
            page = msgs[offset : offset + limit]
        return httpx.Response(200, json={"session_id": sid, "session_found": True, "messages": page})

    def _handle_put_session(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        cur = self.sessions.get(sid) or _sample_cp_session(sid)
        if body:
            if body.get("clear_title"):
                cur["title"] = None
            elif "title" in body:
                cur["title"] = body["title"]
            if body.get("clear_ended_at"):
                cur["ended_at"] = None
            elif "ended_at" in body:
                cur["ended_at"] = "2026-11-30T08:05:00+00:00"
            for k in (
                "source", "profile_name", "model", "cwd", "git_branch",
                "parent_session_id", "archived", "pinned", "hidden", "muted",
            ):
                if k in body:
                    cur[k] = body[k]
            if isinstance(body.get("metadata"), dict):
                cur.setdefault("metadata", {}).update(body["metadata"])
        self.sessions[sid] = cur
        return httpx.Response(200, json={"session": cur})

    def _handle_get_session(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        if sid not in self.sessions:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={"session": self.sessions[sid], "lineage_ids": [sid]})

    def _handle_delete_session(self, sid: str, _request: httpx.Request, _body: Any) -> httpx.Response:
        deleted = self.sessions.pop(sid, None) is not None
        self.messages.pop(sid, None)
        return httpx.Response(200, json={"ok": True, "deleted": deleted, "session_id": sid})


def _sample_cp_session(
    sid: str,
    *,
    profile_name: str = "default",
    source: str = "desktop",
    title: str | None = None,
    archived: bool = False,
    pinned: bool = False,
    message_count: int = 2,
    preview: str = "Hello Aurora",
) -> dict[str, Any]:
    return {
        "id": sid,
        "lineage_id": sid,
        "parent_session_id": None,
        "source": source,
        "profile_name": profile_name,
        "title": title,
        "model": "claude-opus-4-6",
        "cwd": "/home/ubuntu/code",
        "git_branch": "main",
        "archived": archived,
        "pinned": pinned,
        "hidden": False,
        "muted": False,
        "active_turn_state": "idle",
        "active_turn_started_at": None,
        "last_read_at": None,
        "last_activity_at": "2026-11-30T08:00:00+00:00",
        "started_at": "2026-11-30T07:50:00+00:00",
        "ended_at": None,
        "message_count": message_count,
        "input_tokens": 1200,
        "output_tokens": 300,
        "estimated_cost_usd": 0.05,
        "transcript_s3_key": None,
        "state_version": 1,
        "metadata": {"preview": preview, "billing_provider": "anthropic"},
        "preview": preview,
        "model_provider": "anthropic",
    }


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/sessions/test/messages",
        "headers": raw_headers,
        "query_string": b"",
    }
    return Request(scope)


@pytest.fixture
def fake_cp(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    yield cp
    aurora_sessions.set_http_client_for_tests(None)
    client.close()


def test_feature_flag_gating_disables_all_aurora_calls(monkeypatch):
    cp = _FakeControlPlane()
    client = httpx.Client(base_url="http://127.0.0.1:8780", transport=httpx.MockTransport(cp.handler))
    aurora_sessions.set_http_client_for_tests(client)
    try:
        monkeypatch.delenv("HERMES_AURORA_SESSIONS", raising=False)
        assert aurora_sessions.is_aurora_sessions_enabled() is False
        assert aurora_sessions.sync_upsert_session("s1", title="x") is False
        assert aurora_sessions.sync_append_message("s1", role="user", content="hi") is False
        assert aurora_sessions.sync_delete_session("s1") is False
        assert cp.requests == []
    finally:
        aurora_sessions.set_http_client_for_tests(None)
        client.close()


def test_session_db_write_through_all_mutations(fake_cp, tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_wt_1", source="desktop", model="gpt-5", cwd="/tmp/work")
        assert "s_wt_1" in fake_cp.sessions
        assert fake_cp.sessions["s_wt_1"]["model"] == "gpt-5"

        db.append_message("s_wt_1", role="user", content="Hello from write-through", message_uid="u_wt_1")
        assert len(fake_cp.messages["s_wt_1"]) == 1
        assert fake_cp.messages["s_wt_1"][0]["content"] == "Hello from write-through"
        assert fake_cp.messages["s_wt_1"][0]["channel"] == "chat"

        # Lifecycle message classification on write-through
        db.append_message("s_wt_1", role="user", content="[kanban] Card done", message_uid="u_wt_2")
        assert fake_cp.messages["s_wt_1"][1]["channel"] == "lifecycle"

        # Title, pin, archive, mute, end, reopen
        assert db.set_session_title("s_wt_1", "Cutover Verified") is True
        assert fake_cp.sessions["s_wt_1"]["title"] == "Cutover Verified"

        assert db.set_session_pinned("s_wt_1", True) is True
        assert fake_cp.sessions["s_wt_1"]["pinned"] is True

        assert db.set_session_archived("s_wt_1", True) is True
        assert fake_cp.sessions["s_wt_1"]["archived"] is True

        assert db._set_lineage_column("muted", "s_wt_1", 1) is True
        assert fake_cp.sessions["s_wt_1"]["muted"] is True

        db.end_session("s_wt_1", "user_exit")
        assert fake_cp.sessions["s_wt_1"]["ended_at"] is not None

        db.reopen_session("s_wt_1")
        assert fake_cp.sessions["s_wt_1"]["ended_at"] is None

        # Delete write-through
        assert db.delete_session("s_wt_1") is True
        assert "s_wt_1" not in fake_cp.sessions
    finally:
        db.close()


def test_session_db_write_through_never_fails_local_sqlite_when_aurora_down(fake_cp, tmp_path):
    fake_cp.fail_writes = True
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("s_resilient", source="desktop")
        msg_id = db.append_message("s_resilient", role="user", content="Must still save locally")
        assert msg_id > 0
        assert db.get_session("s_resilient") is not None
        assert db.set_session_title("s_resilient", "Local Still Works") is True
        assert db.get_session_title("s_resilient") == "Local Still Works"
    finally:
        db.close()


def test_web_router_get_sessions_serves_from_aurora_without_touching_sqlite(fake_cp, monkeypatch):
    fake_cp.sessions["s1"] = _sample_cp_session("s1", profile_name="default", title="Active Default", pinned=True)
    fake_cp.sessions["s2"] = _sample_cp_session("s2", profile_name="default", title="Archived Default", archived=True)
    fake_cp.sessions["s3"] = _sample_cp_session("s3", profile_name="bb-tuner", title="Other Profile")

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(sessions_router, "_open_session_db_for_profile", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_session_db_path_for_profile", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_cron_default_profile", lambda: "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: None)
    monkeypatch.setattr(sessions_router, "stamp_automated", lambda rows, home: rows)
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(sessions_router, ann, lambda rows, **kw: rows)

    res = sessions_router.get_sessions(limit=20, offset=0, archived="exclude", order="recent", profile=None)
    assert res["total"] == 1
    assert [s["id"] for s in res["sessions"]] == ["s1"]
    row = res["sessions"][0]
    assert row["profile"] == "default"
    assert row["is_default_profile"] is True
    assert row["pinned"] is True
    assert row["archived"] is False
    assert isinstance(row["started_at"], float)
    assert isinstance(row["last_active"], float)
    assert row["preview"] == "Hello Aurora"
    assert row["model_provider"] == "anthropic"


def test_web_router_profiles_sessions_serves_all_profiles_with_profile_totals(fake_cp, monkeypatch):
    fake_cp.sessions["s_def"] = _sample_cp_session("s_def", profile_name="default", title="Default Chat")
    fake_cp.sessions["s_bb"] = _sample_cp_session("s_bb", profile_name="bb-tuner", title="BB Tuner Chat")
    fake_cp.sessions["s_cron"] = _sample_cp_session("s_cron", profile_name="default", source="cron", title="Cron")

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(profiles_router, "_read_profile_db", _forbid_sqlite)
    monkeypatch.setattr(profiles_router, "_profile_targets", lambda label: [])
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(profiles_router, ann, lambda rows, **kw: rows)

    res = profiles_router.get_profiles_sessions(
        limit=20, offset=0, archived="exclude", order="recent", profile="all", exclude_sources="cron"
    )
    assert res["total"] == 2
    assert res["profile_totals"] == {"default": 1, "bb-tuner": 1}
    assert {s["id"] for s in res["sessions"]} == {"s_def", "s_bb"}
    assert res["errors"] == []
    assert res["storage"] == {}


def test_web_router_detail_and_messages_and_delta_from_aurora(fake_cp, monkeypatch):
    fake_cp.sessions["s_det"] = _sample_cp_session("s_det", profile_name="default", title="Detail Session")
    fake_cp.messages["s_det"] = [
        {
            "id": 10,
            "message_uid": "m10",
            "session_id": "s_det",
            "role": "user",
            "channel": "chat",
            "content": "First question",
            "tool_name": None,
            "tool_call_id": None,
            "tool_calls": None,
            "attachments": [],
            "token_count": 5,
            "finish_reason": None,
            "created_at": "2026-11-30T08:00:00+00:00",
            "metadata": {},
        },
        {
            "id": 11,
            "message_uid": "m11",
            "session_id": "s_det",
            "role": "assistant",
            "channel": "chat",
            "content": "First answer",
            "tool_name": None,
            "tool_call_id": None,
            "tool_calls": None,
            "attachments": [],
            "token_count": 8,
            "finish_reason": "stop",
            "created_at": "2026-11-30T08:00:05+00:00",
            "metadata": {"reasoning": "Thought carefully"},
        },
    ]

    def _forbid_sqlite(*args, **kwargs):
        raise AssertionError("SQLite must not be opened when Aurora is healthy")

    monkeypatch.setattr(sessions_router, "_with_db", _forbid_sqlite)
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: None)
    monkeypatch.setattr(sessions_router, "annotate_kanban_activity", lambda rows, **kw: rows)

    detail = sessions_router._session_detail_read("s_det", profile=None)
    assert detail["id"] == "s_det"
    assert detail["title"] == "Detail Session"
    assert detail["_lineage_ids"] == ["s_det"]

    with pytest.raises(HTTPException) as exc_404:
        sessions_router._session_detail_read("missing_id", profile=None)
    assert exc_404.value.status_code == 404

    req = _make_request()
    page = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_det", profile=None, limit=50, offset=0, order="latest",
            include_compacted=False, inline_images=True, after_id=None,
        )
    )
    assert page["session_id"] == "s_det"
    assert [m["id"] for m in page["messages"]] == [10, 11]
    assert page["messages"][1]["reasoning"] == "Thought carefully"
    assert page["pagination"]["returned"] == 2

    delta = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_det", profile=None, limit=50, offset=0, order=None,
            include_compacted=False, inline_images=True, after_id=10,
        )
    )
    assert delta["delta"]["anchor_found"] is True
    assert delta["delta"]["has_more"] is False
    assert [m["id"] for m in delta["messages"]] == [11]


def test_web_router_graceful_fallback_to_sqlite_when_aurora_errors(fake_cp, monkeypatch, tmp_path):
    fake_cp.fail_reads = True
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    try:
        # Write locally with Aurora writes failing too — local DB still has the row
        fake_cp.fail_writes = True
        db.create_session("s_fallback", source="desktop")
        db.set_session_title("s_fallback", "SQLite Fallback Row")
        db.append_message("s_fallback", role="user", content="Saved in SQLite")
    finally:
        db.close()

    monkeypatch.setattr(sessions_router, "_open_session_db_for_profile", lambda p, read_only=True: SessionDB(db_path=db_path, read_only=read_only))
    monkeypatch.setattr(sessions_router, "_session_db_path_for_profile", lambda p: db_path)
    monkeypatch.setattr(sessions_router, "_cron_default_profile", lambda: "default")
    monkeypatch.setattr(sessions_router, "_history_profile_home", lambda p: tmp_path)
    monkeypatch.setattr(sessions_router, "stamp_automated", lambda rows, home: rows)
    for ann in (
        "annotate_kanban_activity", "annotate_goal_activity", "annotate_cron_activity",
        "annotate_background_activity", "annotate_turn_activity", "annotate_subagent_activity",
        "annotate_review_wait",
    ):
        monkeypatch.setattr(sessions_router, ann, lambda rows, **kw: rows)

    res = sessions_router.get_sessions(limit=20, offset=0, archived="exclude", order="recent", profile=None)
    assert res["total"] == 1
    assert [s["id"] for s in res["sessions"]] == ["s_fallback"]

    # Also verify detail + messages fallback to SQLite on Aurora 503
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    det = sessions_router._session_detail_read("s_fallback", profile=None)
    assert det["id"] == "s_fallback"
    assert det["title"] == "SQLite Fallback Row"

    req = _make_request()
    msgs = asyncio.run(
        sessions_router.get_session_messages(
            req, "s_fallback", profile=None, limit=50, offset=0, order="latest",
            include_compacted=False, inline_images=True, after_id=None,
        )
    )
    assert msgs["session_id"] == "s_fallback"
    assert len(msgs["messages"]) == 1
    assert msgs["messages"][0]["content"] == "Saved in SQLite"


def test_web_router_search_from_aurora(fake_cp, monkeypatch):
    fake_cp.sessions["s_find_me"] = _sample_cp_session("s_find_me", title="Aurora Search Target")
    monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
    res = asyncio.run(sessions_router.search_sessions(q="Search Target", limit=10, profile=None))
    assert len(res["results"]) == 1
    assert res["results"][0]["id"] == "s_find_me"


def test_canonical_runtime_mutations_write_through_to_aurora(fake_cp, tmp_path):
    """Desktop Archive / Sidebar / Rename / Delete go through hermes_state_runtime.mutate_runtime_session."""
    from hermes_state_runtime import begin_runtime_epoch, mutate_runtime_session

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        epoch = begin_runtime_epoch(db, instance_id="test-instance")
        db.create_session("s_mut_1", source="desktop", model="gpt-5", cwd="/tmp/work")
        assert fake_cp.sessions["s_mut_1"]["archived"] is False

        # Desktop Archive lands in mutate_runtime_session(..., operation='archive')
        res = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-test",
            session_id="s_mut_1",
            request_id="req-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert res["archived"] is True
        assert fake_cp.sessions["s_mut_1"]["archived"] is True

        # Desktop Sidebar pin + unarchive + rename
        res2 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-test",
            session_id="s_mut_1",
            request_id="req-pin-1",
            operation="sidebar",
            payload={"pinned": True, "archived": False, "title": "Renamed Via Mutation"},
            expected_revision=res["revision"],
        )
        assert res2["pinned"] is True
        assert res2["archived"] is False
        assert res2["title"] == "Renamed Via Mutation"
        assert fake_cp.sessions["s_mut_1"]["pinned"] is True
        assert fake_cp.sessions["s_mut_1"]["archived"] is False
        assert fake_cp.sessions["s_mut_1"]["title"] == "Renamed Via Mutation"
    finally:
        db.close()


def test_aurora_primary_full_lifecycle_creates_zero_sqlite_files(fake_cp, monkeypatch, tmp_path):
    """HERMES_AURORA_PRIMARY=1 runs create -> append -> mutate -> read -> search -> admit -> delete with ZERO SQLite."""
    from hermes_state_runtime import (
        RuntimeStoreError,
        admit_session_input,
        begin_runtime_epoch,
        list_session_admissions,
        mutate_runtime_session,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    never_db = tmp_path / "never_created_state.db"

    db = SessionDB(db_path=never_db)
    try:
        assert not never_db.exists()
        epoch = begin_runtime_epoch(db, instance_id="mbp-local-pg")
        assert epoch == 1

        # 1. Create session + append messages natively against Postgres
        db.create_session("s_prim_1", source="desktop", model="claude-opus-4-6", cwd="/Users/daveey/code")
        assert not never_db.exists()

        m1 = db.append_message("s_prim_1", role="user", content="Primary Postgres test", message_uid="pm-1")
        m2 = db.append_message("s_prim_1", role="assistant", content="Zero SQLite confirmed", message_uid="pm-2")
        assert m1 > 0 and m2 > m1

        # 2. Atomic fenced mutations (archive, sidebar rename+pin, conflict check, idempotent replay)
        r1 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert r1["archived"] is True
        assert r1["revision"] == 1

        # Wrong expected_revision raises typed RuntimeStoreError('revision_conflict')
        with pytest.raises(RuntimeStoreError) as exc_rev:
            mutate_runtime_session(
                db,
                epoch=epoch,
                principal_id="desktop-local",
                session_id="s_prim_1",
                request_id="prim-bad-rev",
                operation="rename",
                payload={"title": "Should Fail"},
                expected_revision=0,
            )
        assert exc_rev.value.reason == "revision_conflict"

        # Exact retry of prim-arch-1 replays idempotently
        r1_replay = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-arch-1",
            operation="archive",
            payload={"archived": True},
            expected_revision=0,
        )
        assert r1_replay == r1

        r2 = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-side-2",
            operation="sidebar",
            payload={"archived": False, "pinned": True, "title": "Postgres Primary Session"},
            expected_revision=1,
        )
        assert r2["revision"] == 2
        assert r2["pinned"] is True
        assert r2["title"] == "Postgres Primary Session"

        # 3. Read back session, messages, list, search, and admissions — still ZERO SQLite!
        sess = db.get_session("s_prim_1")
        assert sess is not None
        assert sess["title"] == "Postgres Primary Session"
        assert sess["pinned"] is True
        assert sess["runtime_revision"] == 2

        msgs = db.get_messages("s_prim_1", limit=10)
        assert [m["content"] for m in msgs] == ["Primary Postgres test", "Zero SQLite confirmed"]

        listed = db.list_sessions_rich(limit=10)
        assert [s["id"] for s in listed] == ["s_prim_1"]
        assert db.session_count() == 1

        found = aurora_sessions.search_sessions("Primary Session")
        assert [s["id"] for s in found] == ["s_prim_1"]

        adm = admit_session_input(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="adm-1",
            payload={"text": "Follow-up prompt"},
        )
        assert adm["status"] == "queued"
        assert len(list_session_admissions(db, session_id="s_prim_1", pending_only=True)) == 1

        # 4. Atomic fenced delete
        r_del = mutate_runtime_session(
            db,
            epoch=epoch,
            principal_id="desktop-local",
            session_id="s_prim_1",
            request_id="prim-del-3",
            operation="delete",
            payload={},
            expected_revision=2,
            expected_generation=0,
        )
        assert r_del["deleted"] is True
        assert db.get_session("s_prim_1") is None

        # ZERO SQLite file created at any point!
        assert not never_db.exists()
        assert list(tmp_path.rglob("*.db*")) == []
    finally:
        db.close()


def test_aurora_primary_part_a_and_b_completeness_zero_sqlite(fake_cp, monkeypatch, tmp_path):
    """Verify usage, outcome, mute, gateway peer/routing, turn claim/settle/cancel/recover, stats, timeline, sidebar with ZERO SQLite."""
    from hermes_state_outcome import declare_outcome, get_outcome, set_muted
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        cancel_session_input,
        claim_session_input,
        recover_session_inputs,
        settle_session_input,
    )

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    never_db = tmp_path / "never_part_ab.db"
    db = SessionDB(db_path=never_db)
    try:
        ep = begin_runtime_epoch(db, instance_id="mbp-part-ab")
        db.create_session("s_ab", source="telegram", model="claude-opus-4-6")
        db.append_message("s_ab", role="user", content="Check Part A & B", message_uid="ab-m1")

        # Usage accounting & totals
        db.update_token_counts("s_ab", input_tokens=500, output_tokens=150, estimated_cost_usd=0.04, absolute=True)
        db.queue_token_counts("s_ab", input_tokens=100, output_tokens=50, estimated_cost_usd=0.01)
        assert db.flush_token_counts() is True
        totals = db.usage_totals()
        assert totals["tokens"] == 800

        # Outcome & mute
        decl = declare_outcome("s_ab", {"kind": "done", "summary": "All green"}, db=db)
        assert decl["kind"] == "done"
        assert get_outcome("s_ab", db=db)["summary"] == "All green"
        muted_out = set_muted("s_ab", True, db=db)
        assert muted_out["kind"] == "muted"

        # Gateway peer & routing
        db.record_gateway_session_peer("s_ab", source="telegram", session_key="agent:main:tg:999", chat_id="999", chat_type="dm")
        peer = db.find_latest_gateway_session_for_peer(source="telegram", session_key="agent:main:tg:999")
        assert peer is not None and peer["id"] == "s_ab"
        db.save_gateway_routing_entry("agent:main:tg:999", '{"session_id":"s_ab"}', scope="default")
        assert db.load_gateway_routing_entries(scope="default") == {"agent:main:tg:999": '{"session_id":"s_ab"}'}

        # Turn claim -> settle & cancel -> crash recovery
        a1 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r1", payload={"text": "hi"})
        a2 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r2", payload={"text": "cancel me"})
        claimed = claim_session_input(db, epoch=ep, session_id="s_ab")
        assert claimed["admission_id"] == a1["admission_id"]
        assert claimed["status"] == "started"
        settled = settle_session_input(db, epoch=ep, admission_id=a1["admission_id"], generation=claimed["generation"], outcome="completed")
        assert settled["status"] == "terminal" and settled["outcome"] == "completed"
        cancelled = cancel_session_input(db, epoch=ep, admission_id=a2["admission_id"])
        assert cancelled["outcome"] == "cancelled"

        # Crash recovery on new epoch
        a3 = admit_session_input(db, epoch=ep, principal_id="tg", session_id="s_ab", request_id="r3", payload={"text": "in flight"})
        c3 = claim_session_input(db, epoch=ep, session_id="s_ab")
        assert c3["admission_id"] == a3["admission_id"]
        ep2 = begin_runtime_epoch(db, instance_id="mbp-part-ab-2")
        assert recover_session_inputs(db, epoch=ep2) == 1

        # Web router endpoints (stats, timeline, events, latest-descendant, outcome) with zero SQLite!
        monkeypatch.setattr(sessions_router, "_serving_profile", lambda p: p or "default")
        stats = asyncio.run(sessions_router.get_session_stats(profile=None))
        assert stats["total"] == 1
        tl = asyncio.run(sessions_router.get_session_timeline("s_ab", profile=None, limit=50, after_row_id=0))
        assert len(tl["entries"]) == 1
        evs = asyncio.run(sessions_router.get_session_events_route("s_ab", profile=None))
        assert evs["session_id"] == "s_ab"
        desc = asyncio.run(sessions_router.get_session_latest_descendant("s_ab", profile=None))
        assert desc["session_id"] == "s_ab"

        assert not never_db.exists()
        assert list(tmp_path.rglob("*.db*")) == []
    finally:
        db.close()


def test_aurora_primary_real_session_resume_and_prompt_helpers_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """End-to-end test invoking the REAL tui_gateway session.resume RPC handler + compression/conversation/lease
    SessionDB helpers under HERMES_AURORA_PRIMARY=1 with ZERO SQLite files created or opened."""
    from tui_gateway import methods_session, server as gw_server

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    repo_dir = tmp_path / "repo_alpha"
    repo_dir.mkdir()
    never_db = tmp_path / "state.db"

    db = SessionDB(db_path=never_db)
    # Verify diagnostic/health attributes exist on Aurora-primary SessionDB (prevents AttributeError regressions)
    assert db._db_corrupt is False
    assert db._wal_active is False
    assert db._conn is None

    try:
        # Build a 2-segment compression chain: s_root (ended by compression) -> s_tip (active)
        db.create_session("s_root", source="desktop", model="claude-opus-4-6", cwd=str(repo_dir))
        db.set_session_title("s_root", "Compression Lineage Chat")
        db.append_message("s_root", role="user", content="Earlier question before compaction", message_uid="m-root-1")
        db.append_message("s_root", role="assistant", content="Earlier answer before compaction", message_uid="m-root-2")
        db.end_session("s_root", end_reason="compression")

        db.create_session(
            "s_tip",
            source="desktop",
            model="claude-opus-4-6",
            cwd=str(repo_dir),
            parent_session_id="s_root",
        )
        db.set_session_title("s_tip", "Compression Lineage Chat")
        db.append_message("s_tip", role="user", content="Follow-up after compaction", message_uid="m-tip-1")
        db.append_message("s_tip", role="assistant", content="Latest reply after compaction", message_uid="m-tip-2")

        # Exercise SessionDB lineage, conversation, lease, model_config, and cwd helpers
        assert db.get_compression_chain("s_root") == ["s_root", "s_tip"]
        assert db.get_compression_tip("s_root") == "s_tip"
        assert db.get_compression_lineage("s_tip") == ["s_root", "s_tip"]
        assert db.get_conversation_root("s_tip") == "s_root"
        assert db.resolve_resume_session_id("s_root") == "s_tip"
        assert db.assert_resume_safe("s_tip") == 4
        assert db.assert_resume_safe("s_tip", tip_only=True) == 2

        model_hist, display_hist = db.get_resume_conversations("s_tip")
        assert len(model_hist) == 2
        assert len(display_hist) == 4
        conv = db.get_messages_as_conversation("s_tip", include_ancestors=True, include_row_ids=True)
        assert len(conv) == 4
        prefix = db.get_ancestor_display_prefix("s_tip")
        assert len(prefix) == 2
        assert db.latest_conversation_role("s_tip") == "assistant"
        tail = db.latest_conversation_tail("s_tip")
        assert tail is not None and tail["role"] == "assistant"
        assert db.get_latest_todo_result("s_tip") is None
        assert db.is_kanban_owned_session("s_tip") is False

        # Model config + turn lease lifecycle (used by prompt.submit / run_agent)
        db.seed_session_model_config("s_tip", {"reasoning_effort": "high"})
        db.patch_session_model_config("s_tip", {"custom_flag": True})
        assert db.get_session_model_config_value("s_tip", "reasoning_effort") == "high"
        assert db.get_session_model_config_value("s_tip", "custom_flag") is True

        holder = "test-worker:pid=1"
        assert db.try_acquire_session_turn_lease("s_tip", holder, ttl_seconds=60.0) is True
        assert db.session_turn_lease_owner("s_tip")["holder"] == holder
        assert db.refresh_session_turn_lease("s_tip", holder, ttl_seconds=90.0) is True
        assert db.session_turn_lease_expires_at("s_tip", holder) is not None
        assert db.request_turn_end("s_tip", holder, reason="user_stop") is True
        assert db.turn_end_requested("s_tip", holder) is True
        db.release_session_turn_lease("s_tip", holder)
        assert db.session_turn_lease_owner("s_tip") is None

        # Distinct cwds for projects.tree
        cwds = db.distinct_session_cwds()
        assert any(c["cwd"] == str(repo_dir) for c in cwds)

        # Now invoke the REAL tui_gateway "session.resume" RPC handler (cold + lazy + deferred)
        for mod in (methods_session, gw_server):
            monkeypatch.setattr(mod, "_profile_session_db", lambda _home: (db, False), raising=False)
            monkeypatch.setattr(mod, "_schedule_agent_build", lambda _sid: None, raising=False)
            monkeypatch.setattr(mod, "_schedule_session_cap_enforcement", lambda: None, raising=False)
            monkeypatch.setattr(mod, "_schedule_resume_hydration", lambda *a, **kw: None, raising=False)
            monkeypatch.setattr(mod, "_maybe_schedule_auto_continue", lambda *a, **kw: None, raising=False)
        resume_fn = gw_server._methods["session.resume"]

        # Cold resume targeting root id -> follows compression tip to s_tip and loads full 4-message display history!
        res_cold = resume_fn("rid-cold", {"session_id": "s_root"})
        assert "error" not in res_cold, res_cold
        result_cold = res_cold["result"]
        assert result_cold["resumed"] == "s_tip"
        assert result_cold["message_count"] == 4
        assert len(result_cold["messages"]) == 4

        # Clean up live session registry entry before testing lazy & deferred paths
        gw_server._sessions.pop(result_cold["session_id"], None)

        # Resume by exact title (exercises get_session_by_title -> _resume_follow_tip -> _resume_cold)
        res_by_title = resume_fn("rid-title", {"session_id": "Compression Lineage Chat"})
        assert "error" not in res_by_title, res_by_title
        assert res_by_title["result"]["resumed"] == "s_tip"
        gw_server._sessions.pop(res_by_title["result"]["session_id"], None)

        res_lazy = resume_fn("rid-lazy", {"session_id": "s_tip", "lazy": True})
        assert "error" not in res_lazy, res_lazy
        assert res_lazy["result"]["resumed"] == "s_tip"
        assert res_lazy["result"]["message_count"] == 2
        gw_server._sessions.pop(res_lazy["result"]["session_id"], None)

        res_def = resume_fn("rid-def", {"session_id": "s_tip", "defer_history": True})
        assert "error" not in res_def, res_def
        assert res_def["result"]["hydrating"] is True
        assert res_def["result"]["resumed"] == "s_tip"
        gw_server._sessions.pop(res_def["result"]["session_id"], None)

        assert not never_db.exists()
        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()



def test_aurora_primary_real_profiles_projects_tree_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """End-to-end test invoking REAL get_profiles_projects_tree + project_tree_rows under
    HERMES_AURORA_PRIMARY=1 with profile homes containing ZERO state.db files on disk."""
    from tui_gateway import methods_projects

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    home_default = tmp_path / "home_default"
    home_default.mkdir()
    repo_a = tmp_path / "workspace_alpha"
    repo_a.mkdir()
    repo_b = tmp_path / "workspace_beta"
    repo_b.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home_default))

    # Populate two sessions in different workspaces via primary SessionDB (zero SQLite!)
    db = SessionDB(db_path=home_default / "state.db")
    try:
        db.create_session("s_proj_1", source="desktop", model="claude-opus-4-6", cwd=str(repo_a))
        db.set_session_title("s_proj_1", "Alpha Feature")
        db.append_message("s_proj_1", role="user", content="Build alpha", message_uid="p1-m1")

        db.create_session("s_proj_2", source="desktop", model="claude-opus-4-6", cwd=str(repo_b))
        db.set_session_title("s_proj_2", "Beta Fix")
        db.append_message("s_proj_2", role="user", content="Fix beta", message_uid="p2-m1")

        # Direct project_tree_rows call on primary SessionDB
        rows = methods_projects.project_tree_rows(db, 200)
        assert {r["id"] for r in rows} == {"s_proj_1", "s_proj_2"}
    finally:
        db.close()

    # Now invoke REAL get_profiles_projects_tree with NO state.db anywhere under tmp_path!
    monkeypatch.setattr(
        profiles_router,
        "_scoped_profile_targets",
        lambda _label, _profile=None: [("default", home_default)],
    )
    tree_resp = profiles_router.get_profiles_projects_tree(preview_limit=3, session_limit=200)
    assert tree_resp["errors"] == [], tree_resp
    assert set(tree_resp["scoped_session_ids"]) == {"s_proj_1", "s_proj_2"}, tree_resp
    assert len(tree_resp["projects"]) >= 1, tree_resp
    returned_sids = {
        s["id"]
        for proj in tree_resp["projects"]
        for s in (proj.get("previewSessions") or [])
    }
    assert {"s_proj_1", "s_proj_2"}.issubset(returned_sids)

    # Also exercise JSON-RPC projects.tree directly against primary SessionDB
    from tui_gateway import server as gw_server

    db2 = SessionDB(db_path=home_default / "state.db")
    try:
        monkeypatch.setattr(gw_server, "_get_db", lambda: db2, raising=False)
        rpc_tree = gw_server._methods["projects.tree"](
            "rid-tree", {"preview_limit": 3, "session_limit": 200, "include_discovered": False, "hydrate": False}
        )
        assert "error" not in rpc_tree, rpc_tree
        assert set(rpc_tree["result"]["scoped_session_ids"]) == {"s_proj_1", "s_proj_2"}
    finally:
        db2.close()

    assert not (home_default / "state.db").exists()
    assert list(tmp_path.rglob("state.db*")) == []


def test_aurora_primary_gateway_unattended_unknown_and_reap_notices_zero_sqlite(
    fake_cp: _FakeControlPlane, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Covers the two live blockers from hermes-gateway/backend under HERMES_AURORA_PRIMARY=1:
    1. gateway/session_unattended_unknown.py (settle_recovered_unattended) — previously crashed on db._read_pool
    2. tui_gateway/reap_notices.py (killed_subagents + retry_pending_killed_notices) — previously called db._read_all
    3. gateway/run_runtime.py / gateway/run_idle_exit.py / tui_gateway/notice_candidates.py / notice_guarantee.py
    4. aurora_sessions._aurora_cp_token() fallback-reads local ~/.hermes/aurora-cp.env on loopback URLs."""
    from gateway.session_unattended_unknown import settle_recovered_unattended
    from hermes_state_keys import CRON_PRINCIPAL_ID
    from hermes_state_runtime import (
        admit_session_input,
        begin_runtime_epoch,
        claim_session_input,
        list_session_admissions,
        recover_session_inputs,
    )
    from tui_gateway import notice_candidates, notice_guarantee, reap_notices

    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    never_db = tmp_path / "state.db"

    # Verify _aurora_cp_token() fallback-reads local aurora-cp.env when env vars are unset
    monkeypatch.delenv("HERMES_AURORA_CP_TOKEN", raising=False)
    monkeypatch.delenv("HERMES_CP_API_TOKEN", raising=False)
    monkeypatch.setenv("HERMES_AURORA_CP_URL", "http://127.0.0.1:8780")
    (tmp_path / "aurora-cp.env").write_text("HERMES_CP_API_TOKEN=test-loopback-secret\n", encoding="utf-8")
    aurora_sessions._ENV_TOKEN_CACHE = None
    assert aurora_sessions._aurora_cp_token() == "test-loopback-secret"

    db = SessionDB(db_path=never_db)
    # _read_pool, _read_budget, _read_permits MUST exist to prevent AttributeError
    assert hasattr(db, "_read_pool")
    assert hasattr(db, "_read_budget")
    assert hasattr(db, "_read_permits")

    try:
        # 1. Simulate crash recovery of an unattended cron admission + a human admission
        ep1 = begin_runtime_epoch(db, instance_id="gw-boot-1")
        db.create_session("s_cron_1", source="cron", model="claude-opus-4-6")
        db.create_session("s_human_1", source="desktop", model="claude-opus-4-6")

        cron_adm = admit_session_input(
            db, epoch=ep1, principal_id=CRON_PRINCIPAL_ID, session_id="s_cron_1",
            request_id="cron-req-1", payload={"text": "run nightly sweep"},
        )
        human_adm = admit_session_input(
            db, epoch=ep1, principal_id="user:daveey", session_id="s_human_1",
            request_id="human-req-1", payload={"text": "hello human"},
        )
        claim_session_input(db, epoch=ep1, session_id="s_cron_1")
        claim_session_input(db, epoch=ep1, session_id="s_human_1")

        # Boot on new epoch -> recover fences both 'unknown' -> settle_recovered_unattended settles ONLY cron!
        from gateway.session_local_recovery import release_handed_off_receipts

        ep2 = begin_runtime_epoch(db, instance_id="gw-boot-2")
        assert recover_session_inputs(db, epoch=ep2) == 2
        settled = settle_recovered_unattended(db, ep2)
        assert settled == 1
        release_handed_off_receipts(db, epoch=ep2)

        cron_rows = list_session_admissions(db, session_id="s_cron_1", pending_only=False)
        assert cron_rows[0]["admission_id"] == cron_adm["admission_id"]
        assert cron_rows[0]["status"] == "terminal"
        assert cron_rows[0]["outcome"] == "interrupted"

        human_rows = list_session_admissions(db, session_id="s_human_1", pending_only=False)
        assert human_rows[0]["admission_id"] == human_adm["admission_id"]
        assert human_rows[0]["status"] == "unknown"  # human admission stays paused for operator!

        # 2. tui_gateway/reap_notices.py (killed_subagents + retry_pending_killed_notices)
        db.create_session("s_parent", source="desktop", model="claude-opus-4-6")
        db.create_session("s_sub_killed", source="subagent", model="claude-opus-4-6", parent_session_id="s_parent")
        db.set_session_title("s_sub_killed", "Worker Subagent")
        db.append_message("s_sub_killed", role="user", content="Do work", message_uid="sub-m1")
        db.end_session("s_sub_killed", end_reason="startup_orphan_reap")

        killed = reap_notices.killed_subagents(db, ["s_sub_killed"])
        assert len(killed) == 1 and killed[0]["id"] == "s_sub_killed" and killed[0]["parent"] == "s_parent"

        # retry_pending_killed_notices delivers once, then idempotently sees it already delivered
        reap_notices._reset_for_tests()
        notified1 = reap_notices.retry_pending_killed_notices(db, now=time.time())
        assert notified1 == ["s_parent"]
        notified2 = reap_notices.retry_pending_killed_notices(db, now=time.time())
        assert notified2 == []

        # 3. Notice background sweep helpers never crash in primary mode
        assert notice_candidates.rows(db, "SELECT 1") == []
        assert notice_guarantee.candidates(db, now=time.time()) == []
        assert notice_guarantee.started_last_hour(db, "s_parent", now=time.time()) == 0

        # 4. Direct _read_ctx() / _read_all() / _read_one() defense-in-depth never open state.db
        with db._read_ctx() as conn:
            assert conn.execute("SELECT 1").fetchall() == []
        assert db._read_all("SELECT 1") == []
        assert db._read_one("SELECT 1") is None

        assert not never_db.exists()
        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()



def test_aurora_primary_zero_direct_sqlite_opens_for_state_and_shared_db(fake_cp, monkeypatch, tmp_path):
    """Under HERMES_AURORA_PRIMARY=1, NO background observer/annotation/cache/hosted-room caller opens state.db or shared-state.db."""
    import os
    import sqlite3
    from gateway import hosted_rooms
    from gateway.hosted_room_policy_checkpoint import HostedRoomPolicyCheckpoint
    from hermes_cli import (
        goal_session_activity,
        host_change_feed,
        kanban_annotation_lineage,
        kanban_annotation_local,
        kanban_origin_adapter,
        kanban_session_provenance,
        machine_throughput_metrics,
        profile_session_scan_cache,
        review_session_activity,
        session_list_flight,
        sqlite_safe_read,
        subagent_session_activity,
        turn_session_activity,
    )
    from hermes_session_state_events import StateWatcher
    from tui_gateway import automation_replay, kanban_replica_observer, session_notifications

    # Create real decoy SQLite files on disk BEFORE enabling primary mode (mimics hub where legacy files still exist).
    state_db = tmp_path / "state.db"
    shared_db = tmp_path / "shared-state.db"
    for p in (state_db, shared_db):
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE IF NOT EXISTS dummy (id INTEGER PRIMARY KEY)")
        c.commit()
        c.close()
    (tmp_path / "state.db-shm").write_bytes(b"\x00" * 96)

    fake_cp.sessions["s_parent"] = _sample_cp_session("s_parent", title="Parent Chat", source="desktop")
    fake_cp.sessions["s_child"] = {
        **_sample_cp_session("s_child", title="Subagent", source="subagent"),
        "parent_session_id": "s_parent",
        "ended_at": None,
        "started_at": time.time(),
    }

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")

    # Reset caches so every caller executes fresh under HERMES_AURORA_PRIMARY=1.
    goal_session_activity._reset_cache_for_tests()
    subagent_session_activity._reset_cache_for_tests()
    turn_session_activity._reset_cache_for_tests()
    review_session_activity._reset_cache_for_tests()
    machine_throughput_metrics.reset_cache()
    kanban_replica_observer.reset()

    forbidden_opens: list[tuple[str, str]] = []
    real_connect = sqlite3.connect
    real_open = os.open

    def _spy_connect(database, *args, **kwargs):
        s = str(database)
        if "mode=memory" not in s and ("state.db" in s or "shared-state.db" in s):
            forbidden_opens.append(("sqlite3.connect", s))
        return real_connect(database, *args, **kwargs)

    def _spy_open(path, *args, **kwargs):
        s = str(path)
        if "state.db" in s or "shared-state.db" in s:
            forbidden_opens.append(("os.open", s))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)
    monkeypatch.setattr(os, "open", _spy_open)

    # 1. Observers & lock-safe readers
    assert kanban_replica_observer.fingerprint(state_db) is None
    assert host_change_feed.state_key(state_db) is host_change_feed.UNKNOWN
    assert session_list_flight.data_stamp(state_db) is None
    assert sqlite_safe_read.pread_lock_safe(tmp_path / "state.db-shm", 0, 96) is None

    # 2. Scan cache & StateWatcher
    cache = profile_session_scan_cache.ProfileSessionScanCache()
    assert cache.read(tmp_path, "k", lambda: ["ok"]) == ["ok"]
    assert cache._profiles == {}
    StateWatcher(store=None, path=state_db)()

    # 3. Session activity annotations & throughput metrics
    assert goal_session_activity.active_goal_sessions() == frozenset()
    rows = [{"id": "s_parent", "profile": "default"}]
    subagent_session_activity.annotate_subagent_activity(rows)
    assert turn_session_activity.live_turn_session_ids() == frozenset()
    review_session_activity.annotate_review_wait(rows)
    assert machine_throughput_metrics.counters(tmp_path) == {}
    assert machine_throughput_metrics.provider_counters(tmp_path) == {}

    # 4. Kanban annotation / lineage / origin / provenance
    assert "s_parent" in kanban_annotation_local.profile_sessions({"s_parent", "s_missing"})
    ids_key, _edges = kanban_annotation_lineage.key(state_db)
    assert "s_parent" in ids_key
    assert kanban_origin_adapter._resolve_session(state_db, "s_parent") == "s_parent"
    sources, readable = kanban_session_provenance._read_sources(str(state_db), ["s_parent"])
    assert readable is True and sources.get("s_parent") == "desktop"

    # 5. Notifications lineage & automation replay
    session_notifications._lineage_memo.clear()
    assert session_notifications._session_lineage("s_child") == ("s_parent",)
    assert automation_replay._has_journal(tmp_path) is False

    # 6. Hosted rooms (shared-state.db redirected to shared in-memory SQLite, ZERO disk opens!)
    hosted_rooms.prune_disbanded_rooms(shared_db)
    HostedRoomPolicyCheckpoint(shared_db)
    assert hosted_rooms.probe_hosted_room(shared_db, room_id="room-none") is False

    # 7. Background sweepers & Desktop change_watcher (zero state.db / shared-state.db handles!)
    from gateway import delivery_ledger
    from hermes_cli import kanban_awaiting
    from tools import async_delegation, async_delegation_idle
    from tui_gateway import change_watcher, kanban_unloaded_gates, producer_admission

    assert producer_admission.sweep_once() == []
    assert async_delegation_idle.ledger_quiet(state_db) is True
    conn_deleg = async_delegation.open_state_db(state_db, "state.db (test)")
    conn_deleg.close()
    assert (tmp_path / "async-delegations.db").exists()
    assert delivery_ledger._db_path().name == "delivery-ledger.db"
    assert kanban_awaiting.tui_chat_reachable("s_parent") is True
    assert kanban_unloaded_gates._session_empty("delegation").pending is False
    assert kanban_unloaded_gates._session_empty("reap").pending is False
    assert change_watcher._db_content_sig(shared_db, {}, lambda c, k: (None, False)) is None
    sig = change_watcher._session_db_content_sig(state_db)
    assert sig is not None and sig[0] == "aurora"
    assert change_watcher._moved_sessions(tmp_path, 0, 10) == []

    assert forbidden_opens == [], f"Unexpected disk opens under HERMES_AURORA_PRIMARY=1: {forbidden_opens}"


def test_aurora_primary_cold_session_sidebar_and_delete_mutations(fake_cp, monkeypatch, tmp_path):
    """Under HERMES_AURORA_PRIMARY=1, cold sessions (legacy timestamp IDs, local-* IDs, and
    messaging rows) can be archived, renamed, pinned, and deleted without cold-mounting SQLite
    state_meta receipts, while ownership/profile/missing checks still fail closed."""
    import asyncio
    from types import SimpleNamespace

    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_mutations import mutate_session
    from hermes_state import SessionDB
    from hermes_state_runtime import RuntimeStoreError, begin_runtime_epoch

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")

    fake_cp.sessions["20261128_030825_227faf"] = {
        **_sample_cp_session("20261128_030825_227faf", title="Investigate token usage", source="desktop"),
        "metadata": {
            "user_id": "uid:1000",
            "chat_id": "20261128_030825_227faf",
            "session_key": "agent:main:local:dm:20261128_030825_227faf",
            # Backfilled legacy SQLite counters inside metadata must NOT shadow top-level 0!
            "runtime_revision": 6,
            "runtime_generation": "7",
        },
        "runtime_revision": 0,
        "runtime_generation": 0,
    }
    fake_cp.sessions["local-abc123"] = {
        **_sample_cp_session("local-abc123", title="Coglet Orchestrator", source="cli"),
        "metadata": {
            "user_id": "uid:1000",
            "chat_id": "local-abc123",
            "session_key": "agent:main:local:dm:local-abc123",
        },
        "runtime_revision": 2,
        "runtime_generation": 1,
    }
    fake_cp.sessions["xdm_1"] = {
        **_sample_cp_session("xdm_1", title="X DM", source="x-dm"),
        "metadata": {
            "user_id": "@regardthefrost",
            "chat_id": "xdm_1",
            "session_key": "agent:main:x-dm:dm:xdm_1",
        },
        "runtime_revision": 1,
        "runtime_generation": 0,
    }
    fake_cp.sessions["foreign_local"] = {
        **_sample_cp_session("foreign_local", title="Other user chat", source="desktop"),
        "metadata": {
            "user_id": "uid:9999",
            "chat_id": "foreign_local",
            "session_key": "agent:main:local:dm:foreign_local",
        },
        "runtime_revision": 0,
        "runtime_generation": 0,
    }

    db = SessionDB(tmp_path / "state.db")
    try:
        epoch = begin_runtime_epoch(db, instance_id="inst-cold-archive")
        runner = SimpleNamespace(_draining=False, session_store=None)
        authority = SessionAuthority(
            runner, profile_id=str(tmp_path), instance_id="inst-cold-archive", db=db, epoch=epoch
        )
        actor = SessionActor(
            subject="uid:1000",
            profile_id=str(tmp_path),
            transport_id="t1",
            capabilities=frozenset({"session:read", "session:control"}),
        )

        # 1. Cold legacy timestamp-ID desktop session: top-level 0 must not fall back to
        # metadata's stale counters (6/'7'), and archive succeeds (previously 404 not_found).
        snap_legacy = db.get_session("20261128_030825_227faf")
        assert snap_legacy is not None
        assert snap_legacy["runtime_revision"] == 0
        assert snap_legacy["runtime_generation"] == 0
        res_legacy = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "20261128_030825_227faf"),
                {
                    "session_id": "20261128_030825_227faf",
                    "request_id": "req-archive-legacy",
                    "expected_revision": snap_legacy["runtime_revision"],
                    "expected_generation": snap_legacy["runtime_generation"],
                    "operation": "sidebar",
                    "payload": {"archived": True, "pinned": False},
                },
            )
        )
        assert res_legacy["archived"] is True
        assert fake_cp.sessions["20261128_030825_227faf"]["archived"] is True

        # 2. Cold local-* session: sidebar patch succeeds (previously 503 storage_unavailable).
        res_local = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "local-abc123"),
                {
                    "session_id": "local-abc123",
                    "request_id": "req-unread-local",
                    "expected_revision": 2,
                    "expected_generation": 1,
                    "operation": "sidebar",
                    "payload": {"unread": False},
                },
            )
        )
        assert res_local["unread"] is False

        # 3. Cold messaging chat with remote peer user_id: archive succeeds.
        res_msg = asyncio.run(
            mutate_session(
                authority,
                actor,
                SessionRef(str(tmp_path), "xdm_1"),
                {
                    "session_id": "xdm_1",
                    "request_id": "req-archive-xdm",
                    "expected_revision": 1,
                    "expected_generation": 0,
                    "operation": "sidebar",
                    "payload": {"archived": True},
                },
            )
        )
        assert res_msg["archived"] is True
        assert fake_cp.sessions["xdm_1"]["archived"] is True

        # 4. Foreign-owned cold local session is still refused with permission_denied.
        with pytest.raises(RuntimeStoreError) as exc_perm:
            asyncio.run(
                mutate_session(
                    authority,
                    actor,
                    SessionRef(str(tmp_path), "foreign_local"),
                    {
                        "session_id": "foreign_local",
                        "request_id": "req-foreign",
                        "expected_revision": 0,
                        "expected_generation": 0,
                        "operation": "sidebar",
                        "payload": {"archived": True},
                    },
                )
            )
        assert exc_perm.value.reason == "permission_denied"

        # 5. Missing session still raises not_found.
        with pytest.raises(RuntimeStoreError) as exc_missing:
            asyncio.run(
                mutate_session(
                    authority,
                    actor,
                    SessionRef(str(tmp_path), "does-not-exist"),
                    {
                        "session_id": "does-not-exist",
                        "request_id": "req-missing",
                        "expected_revision": 0,
                        "expected_generation": 0,
                        "operation": "sidebar",
                        "payload": {"archived": True},
                    },
                )
            )
        assert exc_missing.value.reason == "not_found"

        # 6. Cold delete succeeds and replays idempotently after the row is gone.
        delete_params = {
            "session_id": "local-abc123",
            "request_id": "req-delete-local",
            "expected_revision": 3,
            "expected_generation": 1,
            "operation": "delete",
            "payload": {},
        }
        res_del = asyncio.run(
            mutate_session(authority, actor, SessionRef(str(tmp_path), "local-abc123"), delete_params)
        )
        assert res_del["deleted"] is True
        assert "local-abc123" not in fake_cp.sessions
        res_del_replay = asyncio.run(
            mutate_session(authority, actor, SessionRef(str(tmp_path), "local-abc123"), delete_params)
        )
        assert res_del_replay == res_del

        assert list(tmp_path.rglob("state.db*")) == []
    finally:
        db.close()


def test_aurora_list_sessions_forwards_child_flags_and_projects_internal_child(monkeypatch, tmp_path):
    captured_params: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/sessions":
            captured_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "id": "s_root",
                            "source": "desktop",
                            "profile_name": "default",
                            "title": "Root",
                            "metadata": {},
                        },
                        {
                            "id": "s_sub",
                            "source": "desktop",
                            "profile_name": "default",
                            "parent_session_id": "s_root",
                            "title": "Subagent: Legacy",
                            "metadata": {"_delegate_from": "s_root"},
                        },
                        {
                            "id": "s_branch",
                            "source": "desktop",
                            "profile_name": "default",
                            "parent_session_id": "s_root",
                            "title": "Branch",
                            "metadata": {"_branched_from": "s_root"},
                        },
                    ],
                    "total": 3,
                    "profile_totals": {"default": 3},
                    "limit": 20,
                    "offset": 0,
                },
            )
        if request.method == "PUT" and request.url.path.startswith("/v1/sessions/"):
            captured_params.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"session": {"id": request.url.path.rsplit("/", 1)[-1]}})
        return httpx.Response(404)

    monkeypatch.setenv("HERMES_AURORA_SESSIONS", "1")
    monkeypatch.setenv("HERMES_AURORA_PRIMARY", "1")
    client = httpx.Client(base_url="http://fake-cp", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(aurora_sessions, "_get_client", lambda: client)

    res = aurora_sessions.list_sessions(profile_name="default", limit=20)
    assert captured_params[-1]["include_children"] == "false"
    assert captured_params[-1]["include_subagents"] == "false"
    by_id = {r["id"]: r for r in res["sessions"]}
    assert by_id["s_root"]["is_internal_child"] is False
    assert by_id["s_sub"]["is_internal_child"] is True
    assert by_id["s_branch"]["is_internal_child"] is False
    assert by_id["s_branch"]["_branched_from"] == "s_root"

    aurora_sessions.list_sessions(profile_name="default", parent_session_id="s_root")
    assert captured_params[-1]["include_children"] == "true"

    aurora_sessions.list_sessions(profile_name="default", include_children=False, include_subagents=True)
    assert captured_params[-1]["include_children"] == "false"
    assert captured_params[-1]["include_subagents"] == "true"

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session(
            "s_new_sub",
            source="subagent",
            parent_session_id="s_root",
            model_config={"_delegate_from": "s_root", "model": "test"},
        )
        put_body = captured_params[-1]
        assert put_body["metadata"]["_delegate_from"] == "s_root"
    finally:
        db.close()
        client.close()





