"""In-memory mock of hermes-control-plane /v1/sessions* and /v1/admissions* for Aurora session tests."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx


class _FakeControlPlane:
    """In-memory mock of hermes-control-plane /v1/sessions* for fast deterministic tests."""

    def __init__(self, *, fail_reads: bool = False, fail_writes: bool = False) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.fail_reads = fail_reads
        self.fail_writes = fail_writes
        self.batch_status_override: int | None = None
        self._msg_seq = 0
        self._epoch_seq = 0
        self.epochs: dict[str, int] = {}
        # Opt-in: serving the latest-epoch read switches gateway fixtures onto typed-epoch paths.
        self.serve_latest_epoch = False
        self.receipts: dict[str, tuple[str, dict[str, Any]]] = {}
        self.admissions: dict[str, dict[str, Any]] = {}
        self.routing: dict[str, dict[str, str]] = {}
        self.compression_lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        self.requests.append((method, path, body))

        is_read = method == "GET" or (method == "POST" and path == "/v1/sessions/batch")
        if is_read and self.fail_reads:
            return httpx.Response(503, json={"detail": "aurora unavailable"})
        if not is_read and method in ("PUT", "POST", "PATCH", "DELETE") and self.fail_writes:
            return httpx.Response(503, json={"detail": "aurora unavailable"})

        exact = {
            ("GET", "/v1/sessions"): self._handle_list_sessions,
            ("POST", "/v1/sessions/batch"): self._handle_batch_sessions,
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
        }
        if self.serve_latest_epoch:
            exact[("GET", "/v1/runtime/epochs/latest")] = self._handle_latest_epoch
        exact = exact.get((method, path))
        if exact is not None:
            return exact(request, body)

        if method in ("GET", "PATCH") and path.startswith("/v1/admissions/"):
            return self._handle_admission_by_id(method, path[len("/v1/admissions/") :], body)

        if path.startswith("/v1/sessions/"):
            return self._dispatch_session_route(method, path[len("/v1/sessions/") :], request, body)

        return httpx.Response(404, json={"detail": f"unhandled {method} {path}"})

    def _dispatch_session_route(
        self, method: str, rest: str, request: httpx.Request, body: Any,
    ) -> httpx.Response:
        subroutes = (
            ("PUT", "/ensure", self._handle_ensure_session),
            ("PATCH", "/lifecycle-state", self._handle_lifecycle_state),
            ("PATCH", "/compression-state", self._handle_compression_state),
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
            "PATCH": self._handle_patch_session,
            "GET": self._handle_get_session,
            "DELETE": self._handle_delete_session,
        }
        fn = session_ops.get(method)
        if fn is not None:
            return fn(rest, request, body)
        return httpx.Response(404, json={"detail": f"unhandled {method} /v1/sessions/{rest}"})

    def _handle_lifecycle_state(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        # Client contract double only; real PostgreSQL lock proofs live in CP tests.
        with self.compression_lock:
            row = self.sessions.get(sid)
            updated = False
            if row is not None:
                meta = row.setdefault("metadata", {})
                op = body["operation"]
                if op == "end" and row.get("ended_at") is None:
                    row["ended_at"] = body["ended_at"] if body.get("ended_at") is not None else time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
                    row["active_turn_state"] = "idle"
                    row["active_turn_started_at"] = None
                    meta["end_reason"] = body["end_reason"]
                    updated = True
                elif op == "cwd":
                    replace = row.get("cwd") != body["cwd"] or body.get("replace_git_meta", False)
                    row["cwd"] = body["cwd"]
                    meta["git_metadata_generation"] = int(meta.get("git_metadata_generation") or 0) + 1
                    if replace or body.get("git_branch"):
                        row["git_branch"] = body.get("git_branch") or None
                    if replace or body.get("git_repo_root"):
                        meta["git_repo_root"] = body.get("git_repo_root") or None
                    updated = True
                elif op == "git_metadata" and row.get("cwd") == body["cwd"] and meta.get("git_metadata_generation") == body["generation"]:
                    if body.get("git_branch"):
                        row["git_branch"] = body["git_branch"]
                        updated = True
                    if body.get("git_repo_root"):
                        meta["git_repo_root"] = body["git_repo_root"]
                        updated = True
            return httpx.Response(200, json={"updated": updated, "session": row})

    def _handle_compression_state(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        # Model the CP row transaction, not a SessionDB instance-local lock.
        with self.compression_lock:
            session = self.sessions.get(sid)
            if session is None:
                return httpx.Response(200, json={"updated": False, "session": None})
            metadata = session.setdefault("metadata", {})
            values = dict(body["values"])
            for key in body["merge_max"]:
                values[key] = max(float(metadata.get(key) or 0), values[key])
            metadata.update(values)
            return httpx.Response(200, json={"updated": True, "session": session})

    def _handle_list_sessions(self, request: httpx.Request, _body: Any) -> httpx.Response:
        params = request.url.params
        archived = params.get("archived", "exclude")
        prof = params.get("profile_name")
        min_msgs = int(params.get("min_messages") or "0")
        source_filter = params.get("source")
        sources_filter = {s for s in (params.get("sources") or "").split(",") if s}
        excl = {s for s in (params.get("exclude_sources") or "").split(",") if s}
        include_children = params.get("include_children", "false").lower() == "true"
        include_subagents = params.get("include_subagents", "false").lower() == "true"
        parent_filter = params.get("parent_session_id")
        title_filter = params.get("title")
        rows = list(self.sessions.values())
        if archived == "exclude":
            rows = [r for r in rows if not r.get("archived")]
        elif archived == "only":
            rows = [r for r in rows if r.get("archived")]
        if prof and prof != "all":
            rows = [r for r in rows if r.get("profile_name") == prof]
        if not include_children and not parent_filter:
            rows = [
                r for r in rows
                if not r.get("parent_session_id")
                or (include_subagents and r.get("source") == "subagent")
            ]
        if source_filter:
            rows = [r for r in rows if r.get("source") == source_filter]
        if sources_filter:
            rows = [r for r in rows if r.get("source") in sources_filter]
        if excl:
            rows = [r for r in rows if r.get("source") not in excl]
        if "local_created_sources" in params:
            local_cs = {s.strip() for s in (params.get("local_created_sources") or "").split(",") if s.strip()}
            rows = [
                r for r in rows
                if r.get("source") != "local"
                or (
                    (r.get("created_source") or (r.get("metadata") or {}).get("created_source")) in local_cs
                    and (r.get("created_source") or (r.get("metadata") or {}).get("created_source")) not in (None, "")
                )
            ]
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

    def _handle_latest_epoch(self, request: httpx.Request, _body: Any) -> httpx.Response:
        prof = request.url.params.get("profile_name") or "default"
        return httpx.Response(200, json={"epoch": self.epochs.get(prof), "profile_name": prof})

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
            or any(q in str(m.get("content") or "").lower() for m in self.messages.get(s["id"], []))
        ]
        return httpx.Response(200, json={"results": results})

    def _handle_admission_steer(self, adm: dict[str, Any], body: dict[str, Any]) -> httpx.Response:
        if adm["status"] == "terminal" and adm.get("outcome") in ("steering", "steered"):
            return httpx.Response(200, json={"admission": adm, "replayed": True})
        if adm["status"] != "queued":
            return httpx.Response(409, json={"detail": {"reason": "admission_started"}})
        epoch = body.get("epoch")
        steer_gen = body["steer_generation"]
        has_started = any(
            other["session_id"] == adm["session_id"]
            and other["status"] == "started"
            and other.get("owner_epoch") == epoch
            and other.get("generation") == steer_gen
            for other in self.admissions.values()
        )
        if not has_started:
            return httpx.Response(409, json={"detail": {"reason": "session_idle"}})
        adm["status"] = "terminal"
        adm["outcome"] = body.get("outcome") or "steering"
        adm["owner_epoch"] = epoch
        adm["generation"] = steer_gen
        return httpx.Response(200, json={"admission": adm, "replayed": False})


    def _handle_admission_revert_steer(self, adm: dict[str, Any], body: dict[str, Any]) -> httpx.Response:
        epoch = body.get("epoch")
        exp_gen = body.get("expected_generation")
        if (
            adm["status"] == "terminal"
            and adm.get("outcome") == "steering"
            and adm.get("owner_epoch") == epoch
            and adm.get("generation") == exp_gen
        ):
            adm["status"] = "queued"
            adm["outcome"] = None
            adm["generation"] = 0
            return httpx.Response(200, json={"admission": adm, "reverted": True})
        return httpx.Response(200, json={"admission": adm, "reverted": False})


    def _apply_admission_transfers(self, claim: dict[str, Any], transfers: dict[str, Any], outcome: str) -> None:
        epoch = claim.get("owner_epoch")
        gen = claim.get("generation")
        final_outcome = "steered" if outcome == "completed" else "interrupted"
        for tid, delivered in transfers.items():
            target = self.admissions.get(str(tid))
            if (
                target is None
                or target["status"] != "terminal"
                or target.get("outcome") != "steering"
                or target.get("owner_epoch") != epoch
                or target.get("generation") != gen
            ):
                continue
            if not delivered:
                target["status"] = "queued"
                target["outcome"] = None
                target["generation"] = 0
            else:
                target["outcome"] = final_outcome


    def _handle_admission_by_id(self, method: str, aid: str, body: Any) -> httpx.Response:
        adm = self.admissions.get(aid)
        if adm is None:
            return httpx.Response(404, json={"detail": {"reason": "not_found"}})
        if method == "GET":
            return httpx.Response(200, json={"admission": adm})
        if method == "PATCH":
            payload_body = body or {}
            if payload_body.get("revert_steer"):
                return self._handle_admission_revert_steer(adm, payload_body)
            if payload_body.get("steer_generation") is not None:
                return self._handle_admission_steer(adm, payload_body)
            exp_status = payload_body.get("expected_status")
            if exp_status and adm["status"] != exp_status:
                return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
            if exp_status == "started" and payload_body.get("epoch") is not None and adm.get("owner_epoch") != payload_body["epoch"]:
                return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
            if payload_body.get("expected_generation") is not None and adm["generation"] != payload_body["expected_generation"]:
                return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
            if payload_body.get("expected_owner_epoch") is not None and adm.get("owner_epoch") != payload_body["expected_owner_epoch"]:
                return httpx.Response(409, json={"detail": {"reason": "stale_generation"}})
            if payload_body.get("status"):
                adm["status"] = payload_body["status"]
            if payload_body.get("outcome"):
                adm["outcome"] = payload_body["outcome"]
            if payload_body.get("result") is not None:
                adm["result"] = payload_body["result"]
            if payload_body.get("status") == "terminal" and isinstance(payload_body.get("transfers"), dict):
                self._apply_admission_transfers(adm, payload_body["transfers"], adm.get("outcome") or "")
            return httpx.Response(200, json={"admission": adm, "replayed": False})
        return httpx.Response(404, json={"detail": f"unhandled {method} /v1/admissions/{aid}"})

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
            "request_id": (body or {}).get("request_id"),
            "status": "queued",
            "outcome": None,
            "intent": (body or {}).get("intent", "queue"),
            "payload": (body or {}).get("payload") or {},
            "owner_epoch": int((body or {}).get("epoch") or 0),
            "revision": int(self.sessions[sid].get("runtime_revision", 0)),
            "generation": int(self.sessions[sid].get("runtime_generation", 0)),
            "seq": len(self.admissions) + 1,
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
                # Stamp the real write time: a fixed date turns window-based readers
                # (reap_notices RETRY_WINDOW_S) into a time bomb once it ages out.
                cur["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
            for k in (
                "source", "profile_name", "model", "cwd", "git_branch",
                "parent_session_id", "archived", "pinned", "hidden", "muted",
                "active_turn_state",
            ):
                if k in body:
                    cur[k] = body[k]
            if isinstance(body.get("metadata"), dict):
                cur.setdefault("metadata", {}).update(body["metadata"])
        self.sessions[sid] = cur
        return httpx.Response(200, json={"session": cur})

    def _handle_ensure_session(self, sid: str, request: httpx.Request, body: Any) -> httpx.Response:
        # Client contract simulation ONLY, not evidence of PostgreSQL atomicity.
        # Mirrors the deployed CP ensure precedence (hermes-control-plane PR23):
        #   1. Stored non-null model_config (incl. {} / reset-only) wins; ALL incoming
        #      flat lineage keys are discarded.
        #   2. Else, if ANY stored non-null flat lineage marker exists: discard ALL
        #      incoming flat markers, keep the stored set, and for an incoming
        #      model_config object strip ALL its lineage keys then inject the stored
        #      non-null flat markers.
        #   3. Else (config absent/null, no markers): accept incoming normally.
        # The other creation fields keep any stored non-null value.
        with self.compression_lock:
            stored = (self.sessions.get(sid) or {}).get("metadata") or {}
            incoming = dict((body or {}).get("metadata") or {})
            markers = ("_delegate_from", "_branched_from", "_reset_from")
            if stored.get("model_config") is not None:
                for key in markers:
                    incoming.pop(key, None)
            else:
                historical = {k: stored[k] for k in markers if stored.get(k) is not None}
                if historical:
                    for key in markers:
                        incoming.pop(key, None)
                    if isinstance(incoming.get("model_config"), dict):
                        incoming["model_config"] = {
                            **{k: v for k, v in incoming["model_config"].items() if k not in markers},
                            **historical,
                        }
            for key in ("system_prompt", "origin_json", "transport_profile", "model_config"):
                if stored.get(key) is not None:
                    incoming.pop(key, None)
            return self._handle_put_session(sid, request, {**(body or {}), "metadata": incoming})

    def _handle_patch_session(self, sid: str, _request: httpx.Request, body: Any) -> httpx.Response:
        # Existing-only metadata merge, matching the CP's row-locked PATCH.
        row = self.sessions.get(sid)
        if row is None:
            return httpx.Response(404, json={"detail": f"Session {sid} not found"})
        if isinstance(body, dict):
            for k in (
                "title", "model", "cwd", "git_branch",
                "archived", "pinned", "hidden", "muted", "active_turn_state",
            ):
                if k in body and body[k] is not None:
                    row[k] = body[k]
            if isinstance(body.get("metadata"), dict):
                row.setdefault("metadata", {}).update(body["metadata"])
        return httpx.Response(200, json={"session": row})

    def _handle_batch_sessions(self, _request: httpx.Request, body: Any) -> httpx.Response:
        if self.batch_status_override is not None:
            return httpx.Response(self.batch_status_override, json={"detail": "override"})
        payload = body or {}
        raw_ids = payload.get("session_ids") or []
        if len(raw_ids) > 500:
            return httpx.Response(422, json={"detail": "too many session_ids"})
        prof = (payload.get("profile_name") or "").strip()
        include_lineage = bool(payload.get("include_lineage"))
        found: dict[str, dict[str, Any]] = {}
        for sid in dict.fromkeys(s for s in raw_ids if s):
            sess = self.sessions.get(sid)
            if sess is None:
                continue
            if prof and prof != "all" and sess.get("profile_name") != prof:
                continue
            found[sid] = sess
        out: dict[str, Any] = {"sessions": found}
        if include_lineage:
            by_lin: dict[str, list[str]] = {}
            for s in self.sessions.values():
                lin = str(s.get("lineage_id") or s["id"])
                by_lin.setdefault(lin, []).append(str(s["id"]))
            out["lineage_ids"] = {
                sid: by_lin.get(str(sess.get("lineage_id") or sid)) or [sid]
                for sid, sess in found.items()
            }
        return httpx.Response(200, json=out)

    def _handle_get_session(self, sid: str, request: httpx.Request, _body: Any) -> httpx.Response:
        sess = self.sessions.get(sid)
        if sess is None:
            return httpx.Response(404, json={"detail": "not found"})
        prof = (request.url.params.get("profile_name") or "").strip()
        if prof and prof != "all" and sess.get("profile_name") != prof:
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={"session": sess, "lineage_ids": [sid]})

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
