"""Loopback HTTP tests for all remote Control-Plane-backed Aurora repositories."""
from __future__ import annotations
import copy
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from persistence import (
    AuthorityRefusal,
    CompressionPublishRefused,
    ProfileScope,
    SessionRowMissing,
    TurnLeaseLost,
)
from persistence.aurora import AuroraBackend
from persistence.aurora._base import Context
from persistence.aurora._coordination import AuroraCoordination
from persistence.aurora._local import LocalCoordination
from persistence.aurora._remote_registry import REMOTE_SERVED
from persistence.authority.completions import CompletionRepository
from persistence.aurora._transport import AuroraTransport
from persistence.authority.admissions import (
    AdmissionRepository,
    AdmissionStatus,
    CapturedResult,
    GateRefusal,
)
from persistence.authority.runtime import (
    ApiGenerations,
    Archive,
    ChatPickParams,
    DeferredPick,
    Delete,
    Rename,
    SessionRuntimeRepository,
)
from persistence.conversation.lineage import CompressionChild, LineageRepository
from persistence.conversation.messages import (
    ConversationRequest,
    DelegationDelivery,
    HeldCoverage,
    HeldMessage,
    MessageRepository,
    NewMessage,
    ReplaceMode,
    ResumeTooLarge,
    TranscriptRead,
    TranscriptView,
    Watermark,
)
from persistence.core.conventions import RowVisibility
from persistence.conversation.search import SearchSort, SessionSearch
from persistence.conversation.sessions import (
    NewSession,
    SessionQuery,
    SessionRepository,
)
from persistence.conversation.usage import (
    BillingRoute,
    TokenCounts,
    UsageAnalytics,
    UsageDelta,
    UsageRepository,
    UsageTotalsQuery,
)
from persistence.core.identity import MessageId, SessionId
from persistence.housekeeping.maintenance import SessionMaintenance

STAMP = "2026-12-01T00:00:00+00:00"
STAMP_EPOCH = 1796083200.0


def _session_wire(sid: str, profile: str = "work", **overrides):
    row = dict(
        id=sid,
        lineage_id=overrides.get("lineage_id", sid),
        parent_session_id=None,
        source="cli",
        profile_name=profile,
        title=None,
        model=None,
        cwd=None,
        git_branch=None,
        archived=False,
        pinned=False,
        hidden=False,
        muted=False,
        active_turn_state="idle",
        active_turn_started_at=None,
        last_read_at=None,
        last_activity_at=STAMP,
        started_at=STAMP,
        ended_at=None,
        message_count=0,
        input_tokens=0,
        output_tokens=0,
        estimated_cost_usd=0.0,
        transcript_s3_key=None,
        state_version=1,
        metadata={},
        preview="",
        end_reason=None,
        title_source=None,
        tool_call_count=0,
        git_repo_root=None,
        billing_provider=None,
        model_provider=None,
        created_source=None,
        outcome=None,
        runtime_revision=0,
        runtime_generation=0,
        transcript_revision=0,
        is_internal_child=False,
    )
    row.update(overrides)
    return row


def _message_wire(mid: int, sid: str, **overrides):
    row = dict(
        id=mid,
        message_uid=f"uid-{mid}",
        session_id=sid,
        role="user",
        channel="chat",
        content=f"message {mid}",
        tool_name=None,
        tool_call_id=None,
        tool_calls=None,
        attachments=[],
        token_count=None,
        finish_reason=None,
        created_at=STAMP,
        metadata={},
    )
    row.update(overrides)
    return row


class _FakePlaneHandler(BaseHTTPRequestHandler):
    state: SimpleNamespace

    def log_message(self, *args):
        pass

    def _lineage_of(self, sid: str) -> list[str]:
        row = self.state.sessions.get(sid)
        if not row:
            return [sid]
        lid = row.get("lineage_id") or sid
        members = [r["id"] for r in self.state.sessions.values() if (r.get("lineage_id") or r["id"]) == lid]
        return members or [sid]

    def send_json(self, status: int, body: dict):
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_epoch(self, profile: str, epoch):
        if epoch is None:
            return True
        latest = self.state.epochs.get(profile)
        if latest is None or int(latest) != int(epoch):
            self.send_json(409, {"detail": {"reason": "stale_epoch", "current_epoch": latest}})
            return False
        return True

    def dispatch(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else None
        method = self.command
        self.state.calls.append((method, url.path, query, copy.deepcopy(body)))
        parts = [unquote(p) for p in url.path.strip("/").split("/")]

        handler = _EXACT_ROUTES.get((method, tuple(parts)))
        if handler is not None:
            return handler(self, query, body)
        if len(parts) == 4 and parts[:2] == ["v1", "admissions"] and parts[3] == "return-claim" and method == "POST":
            return self._post_return_claim(parts[2], body)
        if len(parts) == 3 and parts[:2] == ["v1", "admissions"]:
            return self._admission_route(parts[2], method, body)
        if len(parts) >= 3 and parts[:2] == ["v1", "sessions"]:
            return self._session_route(parts, method, query, body)
        return self.send_json(501, {"detail": f"unhandled {method} {url.path}"})

    # ── runtime epochs, recovery & global admissions ──

    def _post_runtime_epoch(self, _query, body):
        prof = body.get("profile_name") or "default"
        self.state.epochs[prof] = self.state.epochs.get(prof, 0) + 1
        return self.send_json(201, {"epoch": self.state.epochs[prof], "profile_name": prof})

    def _get_latest_epoch(self, query, _body):
        prof = query.get("profile_name") or "default"
        return self.send_json(200, {"epoch": self.state.epochs.get(prof), "profile_name": prof})

    def _post_runtime_recover(self, _query, body):
        prof = body.get("profile_name") or "default"
        epoch = int(body["epoch"])
        if not self._check_epoch(prof, epoch):
            return None
        recovered = 0
        for adm in self.state.admissions:
            if adm["profile_name"] != prof or adm["owner_epoch"] == epoch:
                continue
            if adm["status"] == "started":
                adm["status"] = "unknown"
                recovered += 1
            elif adm["status"] == "terminal" and adm["outcome"] == "steering":
                adm["outcome"] = "interrupted"
        return self.send_json(200, {"recovered": recovered, "recovered_workers": 0})

    def _get_runtime_admissions(self, query, _body):
        prof = query.get("profile_name")
        statuses = [s for s in (query.get("statuses") or "").split(",") if s]
        rows = [
            a
            for a in self.state.admissions
            if (not prof or a["profile_name"] == prof) and (not statuses or a["status"] in statuses)
        ]
        rows.sort(key=lambda r: r["seq"])
        if "after_seq" in query:
            after_seq = int(query["after_seq"])
            rows = [r for r in rows if r["seq"] > after_seq]
        page_size = min(int(query.get("limit", 500)), self.state.admission_page_size)
        has_more = len(rows) > page_size
        page = rows[:page_size]
        return self.send_json(
            200,
            {
                "admissions": page,
                "has_more": has_more,
                "next_after_seq": int(page[-1]["seq"]) if has_more and page else None,
            },
        )

    def _post_return_claim(self, aid: str, body: dict):
        adm = next((a for a in self.state.admissions if a["admission_id"] == aid), None)
        if adm is None:
            prof = (body.get("profile_name") or "default").strip() or "default"
            if not self._check_epoch(prof, body.get("epoch")):
                return None
            return self.send_json(404, {"detail": {"reason": "not_found", "detail": f"Admission {aid} not found"}})
        prof = (body.get("profile_name") or adm["profile_name"] or "default").strip() or "default"
        epoch = body.get("epoch")
        generation = body.get("generation")
        if type(epoch) is not int or type(generation) is not int:
            return self.send_json(422, {"detail": {"reason": "invalid_params"}})
        if not self._check_epoch(prof, epoch):
            return None
        if adm["status"] == "queued" and int(adm["generation"]) == 0:
            return self.send_json(200, {"admission": adm, "returned": False})
        session = self.state.sessions.get(adm["session_id"])
        if (
            generation <= 0
            or adm["status"] != "started"
            or int(adm["owner_epoch"]) != epoch
            or int(adm["generation"]) != generation
            or session is None
            or int(session["runtime_generation"]) != generation
        ):
            return self.send_json(409, {"detail": {"reason": "stale_generation"}})
        q_epoch = body.get("queued_owner_epoch")
        adm["status"] = "queued"
        adm["owner_epoch"] = int(adm["owner_epoch"]) if q_epoch is None else int(q_epoch)
        adm["generation"] = 0
        session["runtime_generation"] = generation - 1
        return self.send_json(200, {"admission": adm, "returned": True})

    # ── single admission routes ──

    def _admission_route(self, aid: str, method: str, body):
        adm = next((a for a in self.state.admissions if a["admission_id"] == aid), None)
        if adm is None:
            return self.send_json(404, {"detail": {"reason": "not_found", "detail": f"Admission {aid} not found"}})
        if method == "GET":
            return self.send_json(200, {"admission": adm})
        if method == "PATCH":
            return self._patch_admission(adm, body)
        return self.send_json(501, {"detail": f"unhandled {method} /v1/admissions/{aid}"})

    def _patch_admission_steer(self, adm: dict, body: dict):
        if adm["status"] == "terminal" and adm["outcome"] in ("steering", "steered"):
            return self.send_json(200, {"admission": adm, "replayed": True})
        if adm["status"] != "queued":
            return self.send_json(409, {"detail": {"reason": "admission_started"}})
        gen = int(body["steer_generation"])
        running = any(
            a["session_id"] == adm["session_id"] and a["status"] == "started" and a["generation"] == gen
            for a in self.state.admissions
        )
        if not running:
            return self.send_json(409, {"detail": {"reason": "session_idle"}})
        adm["status"] = "terminal"
        adm["outcome"] = "steering"
        adm["generation"] = gen
        adm["owner_epoch"] = int(body["epoch"])
        return self.send_json(200, {"admission": adm, "replayed": False})

    def _apply_admission_transfers(self, adm: dict, transfers: dict) -> None:
        t_outcome = "steered" if adm["outcome"] == "completed" else "interrupted"
        for tid, delivered in transfers.items():
            t = next((a for a in self.state.admissions if a["admission_id"] == tid), None)
            if not (t and t["status"] == "terminal" and t["outcome"] == "steering"):
                continue
            if delivered:
                t["outcome"] = t_outcome
            else:
                t["status"] = "queued"
                t["outcome"] = None
                t["generation"] = 0

    def _patch_admission(self, adm: dict, body: dict):
        prof = body.get("profile_name") or adm["profile_name"]
        if not self._check_epoch(prof, body.get("epoch")):
            return None
        if body.get("expected_owner_epoch") is not None and adm["owner_epoch"] != body["expected_owner_epoch"]:
            return self.send_json(409, {"detail": {"reason": "stale_generation"}})
        if body.get("revert_steer"):
            ok = adm["status"] == "terminal" and adm["outcome"] == "steering"
            if ok:
                adm["status"] = "queued"
                adm["outcome"] = None
                adm["generation"] = 0
            return self.send_json(200, {"admission": adm, "reverted": ok})
        if body.get("steer_generation") is not None:
            return self._patch_admission_steer(adm, body)
        if body.get("expected_status") and adm["status"] != body["expected_status"]:
            return self.send_json(409, {"detail": {"reason": "stale_generation"}})
        if body.get("expected_generation") is not None and adm["generation"] != body["expected_generation"]:
            return self.send_json(409, {"detail": {"reason": "stale_generation"}})
        if body.get("status"):
            adm["status"] = body["status"]
            if body["status"] == "queued":
                adm["generation"] = 0
                if body.get("queued_owner_epoch") is not None:
                    adm["owner_epoch"] = body["queued_owner_epoch"]
        for field in ("outcome", "result", "payload"):
            if body.get(field) is not None:
                adm[field] = body[field]
        if body.get("transfers"):
            self._apply_admission_transfers(adm, body["transfers"])
        return self.send_json(200, {"admission": adm})

    # ── usage & global session routes ──

    def _get_usage_totals(self, query, _body):
        prof = query.get("profile_name")
        min_m = int(query.get("min_messages", 1))
        inc_arch = query.get("include_archived") == "true"
        rows = [
            r
            for r in self.state.sessions.values()
            if (not prof or r["profile_name"] == prof)
            and r["parent_session_id"] is None
            and r["message_count"] >= min_m
            and (inc_arch or not r["archived"])
        ]
        tokens = sum(r["input_tokens"] + r["output_tokens"] for r in rows)
        cost = sum(float(r["metadata"].get("actual_cost_usd") or r["estimated_cost_usd"] or 0.0) for r in rows)
        return self.send_json(200, {"tokens": tokens, "cost_usd": cost, "by_profile": {}})

    def _get_usage_counters(self, _query, _body):
        return self.send_json(200, {"sessions": len(self.state.sessions), "input_tokens": 99})

    def _get_session_stats(self, query, _body):
        prof = query.get("profile_name")
        srows = [r for r in self.state.sessions.values() if (not prof or r["profile_name"] == prof) and not r["hidden"]]
        sids = {r["id"] for r in srows}
        mcount = sum(1 for m in self.state.messages if m["session_id"] in sids)
        by_src: dict[str, int] = {}
        for r in srows:
            src = r["source"] or "cli"
            by_src[src] = by_src.get(src, 0) + 1
        return self.send_json(200, {
            "total": len(srows),
            "active_store": sum(1 for r in srows if not r["archived"]),
            "archived": sum(1 for r in srows if r["archived"]),
            "messages": mcount,
            "by_source": by_src,
        })

    def _get_session_cwds(self, query, _body):
        prof = query.get("profile_name")
        inc_arch = query.get("include_archived") == "true"
        buckets: dict[str, dict] = {}
        for r in self.state.sessions.values():
            if (prof and r["profile_name"] != prof) or (not inc_arch and r["archived"]) or not r.get("cwd"):
                continue
            b = buckets.setdefault(r["cwd"], {"cwd": r["cwd"], "sessions": 0, "last_active": STAMP_EPOCH})
            b["sessions"] += 1
        return self.send_json(200, {"cwds": list(buckets.values())})

    def _empty_session_ids(self, prof) -> list[str]:
        return [
            r["id"]
            for r in list(self.state.sessions.values())
            if (not prof or r["profile_name"] == prof)
            and r["message_count"] == 0
            and r["ended_at"] is not None
            and not r["archived"]
        ]

    def _get_empty_sessions_count(self, query, _body):
        return self.send_json(200, {"count": len(self._empty_session_ids(query.get("profile_name")))})

    def _delete_empty_sessions(self, query, _body):
        empty_ids = self._empty_session_ids(query.get("profile_name"))
        for eid in empty_ids:
            self.state.sessions.pop(eid, None)
        return self.send_json(200, {"ok": True, "deleted": len(empty_ids), "deleted_ids": empty_ids})

    def _post_sessions_batch(self, _query, body):
        prof = body.get("profile_name")
        smap = {}
        lmap = {}
        for sid in body.get("session_ids") or []:
            row = self.state.sessions.get(sid)
            if row and (not prof or row["profile_name"] == prof):
                smap[sid] = row
                if body.get("include_lineage"):
                    lmap[sid] = self._lineage_of(sid)
        resp = {"sessions": smap}
        if body.get("include_lineage"):
            resp["lineage_ids"] = lmap
        return self.send_json(200, resp)

    def _list_sessions(self, query, _body=None):
        rows = [r for r in self.state.sessions.values() if r["profile_name"] == query.get("profile_name")]
        if query.get("title"):
            rows = [r for r in rows if r["title"] == query["title"]]
        if query.get("parent_session_id"):
            rows = [r for r in rows if r["parent_session_id"] == query["parent_session_id"]]
        archived = query.get("archived", "exclude")
        if archived != "include":
            rows = [r for r in rows if r["archived"] == (archived == "only")]
        if query.get("include_hidden", "false") != "true" and archived != "only":
            rows = [r for r in rows if not r["hidden"]]
        if query.get("source"):
            rows = [r for r in rows if r["source"] == query["source"]]
        if query.get("sources"):
            rows = [r for r in rows if r["source"] in query["sources"].split(",")]
        if query.get("exclude_sources"):
            rows = [r for r in rows if r["source"] not in query["exclude_sources"].split(",")]
        if query.get("cwd_prefix"):
            rows = [r for r in rows if (r["cwd"] or "").startswith(query["cwd_prefix"])]
        rows = [r for r in rows if r["message_count"] >= int(query.get("min_messages", 0))]
        offset, limit = int(query.get("offset", 0)), int(query.get("limit", 100))
        return self.send_json(200, {"sessions": rows[offset : offset + limit], "total": len(rows)})

    def _search_sessions(self, query, _body=None):
        q = (query.get("q") or "").strip().lower()
        prof = query.get("profile_name")
        mode = query.get("mode")
        if mode == "messages":
            inc_inactive = query.get("include_inactive") == "true"
            before_id = int(query["before_id"]) if "before_id" in query else None
            page_size = min(int(query.get("page_size", 100)), self.state.search_page_size)
            hits = []
            for m in sorted(self.state.messages, key=lambda r: r["id"], reverse=True):
                s = self.state.sessions.get(m["session_id"])
                if not s or (prof and s["profile_name"] != prof):
                    continue
                if before_id is not None and m["id"] >= before_id:
                    continue
                meta = m.get("metadata") or {}
                if not inc_inactive and not meta.get("active", True) and not meta.get("compacted", False):
                    continue
                text = m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
                if q in text.lower():
                    hits.append({
                        **s,
                        "id": m["id"],
                        "message_id": m["id"],
                        "session_id": m["session_id"],
                        "role": m["role"],
                        "snippet": text[:120],
                        "timestamp": m["created_at"],
                        "tool_name": m["tool_name"],
                        "session_started": s["started_at"],
                    })
            has_more = len(hits) > page_size
            page = hits[:page_size]
            return self.send_json(
                200,
                {
                    "results": page,
                    "next_before_id": int(page[-1]["id"]) if has_more and page else None,
                },
            )
        results = []
        for s in self.state.sessions.values():
            if prof and s["profile_name"] != prof:
                continue
            if q in s["id"].lower() or q in (s["title"] or "").lower():
                results.append({
                    **s,
                    "session_id": s["id"],
                    "snippet": s["preview"] or s["title"] or f"Session ID: {s['id']}",
                    "role": None,
                })
        limit = int(query.get("limit", 20))
        return self.send_json(200, {"results": results[:limit]})

    # ── per-session routes ──

    def _session_route(self, parts, method, query, body):
        sid = parts[2]
        row = self.state.sessions.get(sid)
        sub = parts[3:]
        handler = _SESSION_ROUTES.get((method, tuple(sub)))
        if handler is None:
            return self.send_json(501, {"detail": f"unhandled session route {method} {sub}"})
        return handler(self, sid, row, query, body)

    def _get_session(self, sid, row, query, _body):
        if row is None or (query.get("profile_name") and row["profile_name"] != query["profile_name"]):
            return self.send_json(404, {"detail": f"Session {sid} not found"})
        return self.send_json(200, {"session": row, "lineage_ids": self._lineage_of(sid)})

    def _put_session(self, sid, _row, _query, body):
        row = self.state.sessions.setdefault(sid, _session_wire(sid))
        for k, v in body.items():
            if k == "metadata":
                row["metadata"].update(v)
            elif k == "clear_ended_at" and v:
                row["ended_at"] = None
            elif k == "clear_last_read_at" and v:
                row["last_read_at"] = None
            else:
                row[k] = v
        return self.send_json(200, {"session": row})

    def _patch_session(self, sid, row, _query, body):
        if row is None:
            return self.send_json(404, {"detail": f"Session {sid} not found"})
        for k, v in body.items():
            if k == "metadata":
                row["metadata"].update(v)
            elif k == "mark_read" and v:
                row["last_read_at"] = STAMP
            else:
                row[k] = v
        return self.send_json(200, {"session": row})

    def _delete_session(self, sid, _row, _query, _body):
        existed = self.state.sessions.pop(sid, None) is not None
        for r in self.state.sessions.values():
            if r["parent_session_id"] == sid:
                r["parent_session_id"] = None
        return self.send_json(200, {"ok": True, "deleted": existed, "session_id": sid})

    def _get_latest_descendant(self, sid, row, _query, _body):
        if row is None:
            return self.send_json(404, {"detail": "not found"})
        override = self.state.latest_descendant_overrides.get(sid)
        if override is not None:
            return self.send_json(200, copy.deepcopy(override))
        cur = sid
        path = [cur]
        for _ in range(50):
            cur_row = self.state.sessions.get(cur)
            cur_is_kanban = bool(
                cur_row
                and (
                    cur_row.get("source") == "kanban"
                    or cur_row.get("created_source") == "kanban"
                    or (cur_row.get("metadata") or {}).get("created_source") == "kanban"
                )
            )
            nxt = None
            for r in self.state.sessions.values():
                if r["parent_session_id"] != cur:
                    continue
                if r["source"] in ("subagent", "tool", "oneshot", "cron"):
                    continue
                if str(r["id"]).startswith("card_sess_"):
                    continue
                mc = r["metadata"].get("model_config") or {}
                if mc.get("session_role") == "card_working_session":
                    continue
                edge_kind = str(mc.get("parent_edge_kind") or "").strip()
                if edge_kind and edge_kind != "compression":
                    continue
                if mc.get("_branched_from") or mc.get("_delegate_from") or mc.get("_reset_from"):
                    continue
                r_is_kanban = (
                    r.get("source") == "kanban"
                    or r.get("created_source") == "kanban"
                    or (r.get("metadata") or {}).get("created_source") == "kanban"
                )
                if r_is_kanban and not cur_is_kanban:
                    continue
                nxt = r["id"]
                break
            if not nxt or nxt in path:
                break
            cur = nxt
            path.append(cur)
        return self.send_json(
            200,
            {"requested_session_id": path[0], "session_id": path[-1], "path": path, "changed": path[-1] != path[0]},
        )

    def _patch_compression_state(self, _sid, row, _query, body):
        if row is None:
            return self.send_json(200, {"updated": False, "session": None})
        values = dict(body.get("values") or {})
        for key in body.get("merge_max") or ():
            prev = row["metadata"].get(key) or 0
            values[key] = max(prev, values[key])
        row["metadata"].update(values)
        return self.send_json(200, {"updated": True, "session": row})

    def _lifecycle_end(self, row, body):
        if row["ended_at"] is not None:
            return self.send_json(200, {"updated": False, "session": row})
        row["ended_at"] = body.get("ended_at") or STAMP
        row["metadata"]["end_reason"] = body["end_reason"]
        return self.send_json(200, {"updated": True, "session": row})

    def _lifecycle_cwd(self, row, body):
        gen = int(row["metadata"].get("git_metadata_generation") or 0) + 1
        row["cwd"] = body["cwd"]
        row["metadata"]["git_metadata_generation"] = gen
        if body.get("git_branch"):
            row["git_branch"] = body["git_branch"]
        if body.get("git_repo_root"):
            row["metadata"]["git_repo_root"] = body["git_repo_root"]
        return self.send_json(200, {"updated": True, "session": row})

    def _lifecycle_git_metadata(self, row, body):
        if row["cwd"] != body.get("cwd") or row["metadata"].get("git_metadata_generation") != body.get("generation"):
            return self.send_json(200, {"updated": False, "session": row})
        if body.get("git_branch"):
            row["git_branch"] = body["git_branch"]
        if body.get("git_repo_root"):
            row["metadata"]["git_repo_root"] = body["git_repo_root"]
        return self.send_json(200, {"updated": True, "session": row})

    def _patch_lifecycle_state(self, _sid, row, _query, body):
        if row is None:
            return self.send_json(200, {"updated": False, "session": None})
        op_handler = _LIFECYCLE_OPS.get(body.get("operation"))
        if op_handler is None:
            return self.send_json(501, {"detail": f"unhandled lifecycle op {body.get('operation')}"})
        return op_handler(self, row, body)

    def _mutate_rename(self, _sid, row, payload, _body, out) -> bool:
        row["title"] = payload["title"].strip()
        out["title"] = row["title"]
        return False

    def _mutate_archive(self, _sid, row, payload, _body, out) -> bool:
        row["archived"] = bool(payload["archived"])
        out["archived"] = row["archived"]
        return False

    def _mutate_delete(self, sid, row, _payload, body, out) -> bool:
        lids = self._lineage_of(sid)
        for lid in lids:
            self.state.sessions.pop(lid, None)
        out.update({
            "deleted": True,
            "deleted_ids": lids,
            "revision": body["expected_revision"] + 1,
            "execution_generation": row["runtime_generation"],
        })
        self.send_json(200, out)
        return True

    def _mutate_model(self, _sid, row, payload, _body, out) -> bool:
        model_name = payload["model"].strip()
        row["model"] = model_name
        if "provider" in payload:
            row["metadata"]["billing_provider"] = payload["provider"].strip()
            row["metadata"]["model_provider"] = payload["provider"].strip()
        if "reasoning" in payload:
            row["metadata"]["reasoning_effort"] = payload["reasoning"].strip()
        out["model"] = model_name
        for k in ("provider", "reasoning"):
            if k in payload:
                out[k] = payload[k]
        return False

    def _mutate_reasoning(self, _sid, row, payload, _body, out) -> bool:
        effort = payload.get("effort")
        if effort is None:
            row["metadata"].pop("reasoning_effort", None)
        else:
            row["metadata"]["reasoning_effort"] = effort.strip()
        out["effort"] = effort.strip() if isinstance(effort, str) else None
        return False

    def _mutate_compress(self, sid, row, payload, _body, _out) -> bool:
        keep_last = int(payload.get("keep_last") or 0)
        active = [m for m in self.state.messages if m["session_id"] == sid and m["metadata"].get("active", True)]
        if 0 < keep_last < len(active):
            to_compact = active[:-keep_last]
        elif keep_last >= len(active) and keep_last > 0:
            to_compact = []
        else:
            to_compact = active
        for m in to_compact:
            m["metadata"]["active"] = False
            m["metadata"]["compacted"] = True
        row["runtime_generation"] += 1
        row["message_count"] = len(active) - len(to_compact)
        return False

    def _post_session_mutate(self, sid, row, _query, body):
        prof = body.get("profile_name") or "default"
        if not self._check_epoch(prof, body.get("epoch")):
            return None
        rkey = (body.get("principal_id"), sid, body.get("request_id"))
        fp = json.dumps(
            {
                "operation": body.get("operation"),
                "payload": body.get("payload") or {},
                "expected_revision": body.get("expected_revision"),
                "expected_generation": body.get("expected_generation"),
            },
            sort_keys=True,
        )
        if rkey in self.state.mutation_receipts:
            old_fp, old_res = self.state.mutation_receipts[rkey]
            if old_fp != fp:
                return self.send_json(409, {"detail": {"reason": "admission_conflict"}})
            return self.send_json(200, dict(old_res))
        if row is None:
            return self.send_json(404, {"detail": {"reason": "not_found"}})
        if row["runtime_revision"] != body["expected_revision"]:
            return self.send_json(409, {"detail": {"reason": "revision_conflict"}})
        if body.get("expected_generation") is not None and row["runtime_generation"] != body["expected_generation"]:
            return self.send_json(409, {"detail": {"reason": "stale_generation"}})
        op = body["operation"]
        payload = body.get("payload") or {}
        out: dict = {"session_id": sid, "operation": op}
        op_handler = _MUTATE_OPS.get(op)
        if op_handler is not None and op_handler(self, sid, row, payload, body, out):
            self.state.mutation_receipts[rkey] = (fp, dict(out))
            return None
        row["runtime_revision"] += 1
        out["revision"] = row["runtime_revision"]
        out["execution_generation"] = row["runtime_generation"]
        self.state.mutation_receipts[rkey] = (fp, dict(out))
        return self.send_json(200, out)

    def _post_session_admission(self, sid, row, _query, body):
        prof = body.get("profile_name") or "default"
        if not self._check_epoch(prof, body.get("epoch")):
            return None
        if row is None:
            return self.send_json(404, {"detail": {"reason": "not_found"}})
        existing = next(
            (
                a
                for a in self.state.admissions
                if a["principal_id"] == body.get("principal_id")
                and a["session_id"] == sid
                and a["request_id"] == body.get("request_id")
            ),
            None,
        )
        if existing is not None:
            if existing["payload"] != body.get("payload"):
                return self.send_json(409, {"detail": {"reason": "admission_conflict"}})
            return self.send_json(200, {"admission": existing, "replayed": True})
        adm = {
            "admission_id": body.get("admission_id") or uuid.uuid4().hex,
            "profile_name": prof,
            "session_id": sid,
            "target_session_id": sid,
            "request_id": body.get("request_id") or "",
            "principal_id": body.get("principal_id") or "",
            "status": "queued",
            "intent": body.get("intent") or "queue",
            "outcome": None,
            "payload": body.get("payload") or {},
            "result": None,
            "owner_epoch": int(body.get("epoch") or 0),
            "revision": row["runtime_revision"],
            "generation": 0,
            "seq": self.state.next_seq,
        }
        self.state.next_seq += 1
        self.state.admissions.append(adm)
        return self.send_json(201, {"admission": adm, "replayed": False})

    def _get_session_admissions(self, sid, _row, query, _body):
        pending_only = query.get("pending_only", "true") == "true"
        rows = [
            a
            for a in self.state.admissions
            if a["session_id"] == sid and (not pending_only or a["status"] in ("queued", "started", "unknown"))
        ]
        rows.sort(key=lambda r: r["seq"])
        if "after_seq" in query:
            after_seq = int(query["after_seq"])
            rows = [r for r in rows if r["seq"] > after_seq]
        page_size = min(int(query.get("limit", 100)), self.state.admission_page_size)
        has_more = len(rows) > page_size
        page = rows[:page_size]
        return self.send_json(
            200,
            {
                "session_id": sid,
                "admissions": page,
                "has_more": has_more,
                "next_after_seq": int(page[-1]["seq"]) if has_more and page else None,
            },
        )

    def _post_claim_admission(self, sid, row, _query, body):
        prof = body.get("profile_name") or "default"
        if not self._check_epoch(prof, body.get("epoch")):
            return None
        if row is None:
            return self.send_json(404, {"detail": {"reason": "not_found"}})
        if any(a["session_id"] == sid and a["status"] == "unknown" for a in self.state.admissions):
            return self.send_json(409, {"detail": {"reason": "unknown_execution"}})
        if any(a["session_id"] == sid and a["status"] == "started" for a in self.state.admissions):
            return self.send_json(200, {"admission": None})
        queued = sorted(
            [a for a in self.state.admissions if a["session_id"] == sid and a["status"] == "queued"],
            key=lambda r: r["seq"],
        )
        head = queued[0] if queued else None
        if body.get("head_admission_id") is not None and (head["admission_id"] if head else None) != body["head_admission_id"]:
            return self.send_json(200, {"admission": None, "head_changed": True})
        if head is None:
            return self.send_json(200, {"admission": None})
        queued_epoch = head["owner_epoch"]
        row["runtime_generation"] += 1
        head["status"] = "started"
        head["owner_epoch"] = int(body.get("epoch") or 0)
        head["generation"] = row["runtime_generation"]
        tmark = max((m["id"] for m in self.state.messages), default=0)
        return self.send_json(200, {"admission": {**head, "transcript_mark": tmark, "queued_owner_epoch": queued_epoch}})

    def _post_session_usage(self, sid, row, _query, body):
        if row is None:
            row = self.state.sessions.setdefault(sid, _session_wire(sid, body.get("profile_name") or "work"))
        row["input_tokens"] += int(body.get("input_tokens") or 0)
        row["output_tokens"] += int(body.get("output_tokens") or 0)
        row["estimated_cost_usd"] += float(body.get("estimated_cost_usd") or 0.0)
        if body.get("model") and not row["model"]:
            row["model"] = body["model"]
        for k in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "api_call_count"):
            if body.get(k):
                row["metadata"][k] = int(row["metadata"].get(k) or 0) + int(body[k])
        for k in ("billing_provider", "billing_base_url", "billing_mode"):
            if body.get(k):
                row["metadata"].setdefault(k, body[k])
        return self.send_json(200, {"session_id": sid, "input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"]})

    def _conv_key(self, sid: str, row) -> str:
        return str((row or {}).get("lineage_id") or sid)

    def _post_turn_lease(self, sid, row, _query, body):
        if row is None:
            return self.send_json(404, {"detail": {"reason": "not_found", "detail": f"Session {sid} not found"}})
        holder = body.get("holder")
        if not holder:
            return self.send_json(400, {"detail": {"reason": "invalid_params", "detail": "holder is required"}})
        ttl = max(0.1, float(300.0 if body.get("ttl_seconds") is None else body["ttl_seconds"]))
        key = self._conv_key(sid, row)
        now = time.time()
        cur = self.state.turn_leases.get(key)
        if cur is not None and cur["holder"] != holder and cur["expires_at"] > now:
            return self.send_json(200, {"acquired": False, "lease": cur})
        acquired_at = cur["acquired_at"] if (cur is not None and cur["holder"] == holder) else now
        lease = {
            "session_id": sid,
            "conversation_id": key,
            "holder": holder,
            "acquired_at": acquired_at,
            "expires_at": now + ttl,
        }
        self.state.turn_leases[key] = lease
        return self.send_json(200, {"acquired": True, "lease": lease})

    def _post_turn_lease_refresh(self, sid, row, _query, body):
        if row is None:
            return self.send_json(200, {"refreshed": False, "lease": None})
        holder = body.get("holder")
        ttl = max(0.1, float(300.0 if body.get("ttl_seconds") is None else body["ttl_seconds"]))
        key = self._conv_key(sid, row)
        cur = self.state.turn_leases.get(key)
        if cur is None or cur["holder"] != holder:
            return self.send_json(200, {"refreshed": False, "lease": None})
        cur["expires_at"] = time.time() + ttl
        return self.send_json(200, {"refreshed": True, "lease": cur})

    def _delete_turn_lease(self, sid, row, query, _body):
        if row is None:
            return self.send_json(200, {"released": False})
        key = self._conv_key(sid, row)
        cur = self.state.turn_leases.get(key)
        if cur is None or cur["holder"] != query.get("holder"):
            return self.send_json(200, {"released": False})
        del self.state.turn_leases[key]
        return self.send_json(200, {"released": True})

    def _get_turn_lease(self, sid, row, _query, _body):
        if row is None:
            return self.send_json(404, {"detail": {"reason": "not_found", "detail": f"Session {sid} not found"}})
        key = self._conv_key(sid, row)
        cur = self.state.turn_leases.get(key)
        if cur is None:
            return self.send_json(200, {"lease": None, "live": False})
        return self.send_json(200, {"lease": cur, "live": cur["expires_at"] > time.time()})

    def _post_session_compact(self, sid, row, _query, body):
        prof = (body.get("profile_name") or "").strip()
        if row is None or (prof and prof != "all" and row["profile_name"] != prof):
            return self.send_json(404, {"detail": f"Session {sid} not found"})
        active_rows = [
            m for m in self.state.messages
            if m["session_id"] == sid and m.get("metadata", {}).get("active", True)
        ]
        active_ids = {m["id"] for m in active_rows}
        rewind_set = {int(rid) for rid in (body.get("rewind_ids") or ()) if int(rid) in active_ids}
        tail_count = int(body.get("tail_count") or 0)
        if body.get("covered_ids") is not None:
            explicit = {int(cid) for cid in body["covered_ids"]}
            carried_outside = sum(1 for rid in rewind_set if rid not in explicit)
            clone_rows = [m for m in active_rows if m["id"] not in (explicit | rewind_set)]
            rewind_set.update(m["id"] for m in clone_rows)
            tail_in = max(0, tail_count - carried_outside)
            if tail_in > 0:
                cov_active = [m for m in active_rows if m["id"] in explicit]
                rewind_set.update(m["id"] for m in cov_active[-tail_in:])
        else:
            wm = body.get("watermark")
            tail_rows = [m for m in active_rows if m["id"] > int(wm)] if wm is not None else []
            below_rows = [m for m in active_rows if m["id"] <= int(wm)] if wm is not None else list(active_rows)
            carried_tail = sum(1 for m in tail_rows if m["id"] in rewind_set)
            clone_rows = [m for m in tail_rows if m["id"] not in rewind_set]
            rewind_set.update(m["id"] for m in tail_rows)
            tail_below = max(0, tail_count - carried_tail)
            if tail_below > 0:
                rewind_set.update(m["id"] for m in below_rows[-tail_below:])
        rewound_count = archived_count = 0
        for m in active_rows:
            if m["id"] in rewind_set:
                m["metadata"]["active"] = False
                m["metadata"]["compacted"] = False
                rewound_count += 1
            else:
                m["metadata"]["active"] = False
                m["metadata"]["compacted"] = True
                archived_count += 1
        inserted_ids: list[int] = []
        for item in body.get("compacted_messages") or ():
            mid = len(self.state.messages) + 1
            msg = _message_wire(mid, sid)
            meta = dict(item.get("metadata") or {})
            meta.update({"active": True, "compacted": False})
            msg.update({k: v for k, v in item.items() if k != "metadata"})
            msg["metadata"] = meta
            self.state.messages.append(msg)
            inserted_ids.append(mid)
        cloned_ids: list[int] = []
        for orig in clone_rows:
            mid = len(self.state.messages) + 1
            clone = copy.deepcopy(orig)
            clone["id"] = mid
            clone["metadata"]["active"] = True
            clone["metadata"]["compacted"] = False
            self.state.messages.append(clone)
            cloned_ids.append(mid)
        if body.get("model_config_patch") is not None:
            mc = dict(row["metadata"].get("model_config") or {})
            for k, v in body["model_config_patch"].items():
                if v is None:
                    mc.pop(k, None)
                else:
                    mc[k] = v
            row["metadata"]["model_config"] = mc
        row["metadata"]["transcript_revision"] = int(row["metadata"].get("transcript_revision") or 0) + 1
        total_active = len(inserted_ids) + len(cloned_ids)
        row["message_count"] = total_active
        return self.send_json(
            200,
            {
                "session_id": sid,
                "inserted": total_active,
                "archived": archived_count,
                "rewound": rewound_count,
                "cloned": len(cloned_ids),
                "message_ids": inserted_ids,
                "cloned_ids": cloned_ids,
            },
        )

    def _post_session_message(self, sid, row, _query, body):
        if row is None:
            return self.send_json(404, {"detail": f"Session {sid} not found"})
        holder = body.get("turn_lease_holder")
        if holder:
            key = self._conv_key(sid, row)
            if self.state.raw_conflict_on_lease:
                return self.send_json(409, {"detail": "turn lease conflict"})
            if key in self.state.turn_leases:
                cur_holder = self.state.turn_leases[key]["holder"]
                if cur_holder != holder:
                    return self.send_json(
                        409,
                        {"detail": {"reason": "turn_lease_lost", "detail": "lease held by another", "current_holder": cur_holder}},
                    )
            elif self.state.enforce_turn_lease_strict:
                return self.send_json(
                    409,
                    {"detail": {"reason": "turn_lease_lost", "detail": "no lease row", "current_holder": None}},
                )
            elif sid in self.state.lease_holders and self.state.lease_holders[sid] != holder:
                return self.send_json(
                    409,
                    {"detail": {"reason": "turn_lease_lost", "detail": "lease held by another", "current_holder": self.state.lease_holders[sid]}},
                )
        msg = _message_wire(len(self.state.messages) + 1, sid)
        msg.update({
            k: v
            for k, v in body.items()
            if k not in ("auto_create_session", "profile_name", "source", "turn_lease_holder", "turn_lease_ttl_seconds")
        })
        self.state.messages.append(msg)
        row["message_count"] += 1
        return self.send_json(201, {"deduplicated": False, "message": msg})

    def _get_session_messages(self, sid, row, query, _body):
        found = bool(row and row["profile_name"] == query.get("profile_name"))
        ids = self._lineage_of(sid) if query.get("include_ancestors") == "true" else [sid]
        include_inactive = query.get("include_inactive", "false") == "true"
        include_compacted = query.get("include_compacted", "false") == "true"
        rows = []
        for m in self.state.messages:
            if m["session_id"] not in ids:
                continue
            meta = m.get("metadata") or {}
            if not include_inactive:
                active = meta.get("active", True)
                compacted = meta.get("compacted", False)
                if include_compacted:
                    if not active and not compacted:
                        continue
                elif not active:
                    continue
            rows.append(m)
        limit = int(query.get("limit", 200))
        res: dict = {"session_id": sid, "session_found": found}
        if "after_id" in query:
            after = int(query["after_id"])
            rows = [m for m in rows if m["id"] > after]
            res.update(messages=rows[:limit], has_more=len(rows) > limit, anchor_found=True)
        else:
            offset = int(query.get("offset", 0))
            if query.get("order") == "latest":
                rows = list(reversed(list(reversed(rows))[offset : offset + limit]))
            else:
                rows = rows[offset : offset + limit]
            res["messages"] = rows
        return self.send_json(200, res)

    def _get_messages_around(self, sid, row, query, _body):
        if row is None:
            return self.send_json(404, {"detail": "not found"})
        rid = int(query["row_id"])
        limit = int(query.get("limit", 120))
        visible = [m for m in self.state.messages if m["session_id"] == sid]
        idx = next((i for i, m in enumerate(visible) if m["id"] == rid), None)
        if idx is None:
            return self.send_json(404, {"detail": "Prompt not found"})
        sliced = visible[idx : idx + limit]
        return self.send_json(200, {
            "session_id": sid,
            "messages": sliced,
            "pagination": {
                "row_id": rid,
                "limit": limit,
                "returned": len(sliced),
                "offset": idx,
                "total": len(visible),
                "has_older": idx > 0,
                "has_newer": idx + len(sliced) < len(visible),
            },
        })

    def _get_session_timeline(self, sid, row, query, _body):
        if row is None:
            return self.send_json(404, {"detail": "not found"})
        after_id = int(query.get("after_row_id", 0))
        limit = int(query.get("limit", 500))
        prompts = [m for m in self.state.messages if m["session_id"] == sid and m["role"] == "user" and m["content"]]
        filtered = [m for m in prompts if m["id"] > after_id]
        page = filtered[:limit]
        has_more = len(filtered) > limit
        entries = [{"row_id": m["id"], "preview": str(m["content"])[:120], "timestamp": STAMP_EPOCH} for m in page]
        return self.send_json(200, {
            "session_id": sid,
            "entries": entries,
            "pagination": {
                "limit": limit,
                "after_row_id": after_id,
                "returned": len(entries),
                "total": len(prompts),
                "has_more": has_more,
                "next_cursor": entries[-1]["row_id"] if has_more and entries else None,
            },
        })

    def _get_session_events(self, sid, row, query, _body):
        if row is None:
            return self.send_json(404, {"detail": "not found"})
        after_id = int(query.get("after_id", 0))
        kind = query.get("event_kind")
        evts = [
            e
            for e in self.state.events
            if e["session_id"] == sid and e["id"] > after_id and (not kind or e["event_kind"] == kind)
        ]
        return self.send_json(200, {"session_id": sid, "events": evts})

    do_GET = do_PUT = do_PATCH = do_POST = do_DELETE = dispatch


_EXACT_ROUTES = {
    ("POST", ("v1", "runtime", "epochs")): _FakePlaneHandler._post_runtime_epoch,
    ("GET", ("v1", "runtime", "epochs", "latest")): _FakePlaneHandler._get_latest_epoch,
    ("POST", ("v1", "runtime", "recover")): _FakePlaneHandler._post_runtime_recover,
    ("GET", ("v1", "runtime", "admissions")): _FakePlaneHandler._get_runtime_admissions,
    ("GET", ("v1", "usage", "totals")): _FakePlaneHandler._get_usage_totals,
    ("GET", ("v1", "usage", "counters")): _FakePlaneHandler._get_usage_counters,
    ("GET", ("v1", "sessions")): _FakePlaneHandler._list_sessions,
    ("GET", ("v1", "sessions", "search")): _FakePlaneHandler._search_sessions,
    ("GET", ("v1", "sessions", "stats")): _FakePlaneHandler._get_session_stats,
    ("GET", ("v1", "sessions", "cwds")): _FakePlaneHandler._get_session_cwds,
    ("GET", ("v1", "sessions", "empty", "count")): _FakePlaneHandler._get_empty_sessions_count,
    ("DELETE", ("v1", "sessions", "empty")): _FakePlaneHandler._delete_empty_sessions,
    ("POST", ("v1", "sessions", "batch")): _FakePlaneHandler._post_sessions_batch,
}

_SESSION_ROUTES = {
    ("GET", ()): _FakePlaneHandler._get_session,
    ("PUT", ()): _FakePlaneHandler._put_session,
    ("PATCH", ()): _FakePlaneHandler._patch_session,
    ("DELETE", ()): _FakePlaneHandler._delete_session,
    ("GET", ("latest-descendant",)): _FakePlaneHandler._get_latest_descendant,
    ("PATCH", ("compression-state",)): _FakePlaneHandler._patch_compression_state,
    ("PATCH", ("lifecycle-state",)): _FakePlaneHandler._patch_lifecycle_state,
    ("POST", ("mutate",)): _FakePlaneHandler._post_session_mutate,
    ("POST", ("admissions",)): _FakePlaneHandler._post_session_admission,
    ("GET", ("admissions",)): _FakePlaneHandler._get_session_admissions,
    ("POST", ("admissions", "claim")): _FakePlaneHandler._post_claim_admission,
    ("POST", ("usage",)): _FakePlaneHandler._post_session_usage,
    ("POST", ("messages",)): _FakePlaneHandler._post_session_message,
    ("GET", ("messages",)): _FakePlaneHandler._get_session_messages,
    ("POST", ("compact",)): _FakePlaneHandler._post_session_compact,
    ("POST", ("turn-lease",)): _FakePlaneHandler._post_turn_lease,
    ("POST", ("turn-lease", "refresh")): _FakePlaneHandler._post_turn_lease_refresh,
    ("DELETE", ("turn-lease",)): _FakePlaneHandler._delete_turn_lease,
    ("GET", ("turn-lease",)): _FakePlaneHandler._get_turn_lease,
    ("GET", ("messages", "around")): _FakePlaneHandler._get_messages_around,
    ("GET", ("timeline",)): _FakePlaneHandler._get_session_timeline,
    ("GET", ("events",)): _FakePlaneHandler._get_session_events,
}

_LIFECYCLE_OPS = {
    "end": _FakePlaneHandler._lifecycle_end,
    "cwd": _FakePlaneHandler._lifecycle_cwd,
    "git_metadata": _FakePlaneHandler._lifecycle_git_metadata,
}

_MUTATE_OPS = {
    "rename": _FakePlaneHandler._mutate_rename,
    "archive": _FakePlaneHandler._mutate_archive,
    "delete": _FakePlaneHandler._mutate_delete,
    "model": _FakePlaneHandler._mutate_model,
    "reasoning": _FakePlaneHandler._mutate_reasoning,
    "compress": _FakePlaneHandler._mutate_compress,
}


@pytest.fixture
def remote_plane(tmp_path):
    """Full loopback fake Control Plane exercising every remote Aurora repository route."""
    state = SimpleNamespace(
        sessions={},
        messages=[],
        admissions=[],
        events=[],
        epochs={},
        calls=[],
        lease_holders={},  # session_id -> active turn_lease_holder
        turn_leases={},  # conversation_id -> CP lease dict
        mutation_receipts={},
        enforce_turn_lease_strict=False,
        raw_conflict_on_lease=False,
        admission_page_size=500,  # lowered by pagination test to exercise after_seq loop
        search_page_size=100,  # lowered by search pagination test to exercise before_id loop
        latest_descendant_overrides={},
        next_seq=1,
    )
    handler_cls = type("Handler", (_FakePlaneHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    transport = AuroraTransport(base_url=f"http://127.0.0.1:{server.server_port}")
    scope = ProfileScope(profile_dir=tmp_path / "work-profile", name="work")
    ctx = Context(transport, scope, read_only=False)
    ro_ctx = Context(transport, scope, read_only=True)
    repos = SimpleNamespace(**{name: cls(ctx) for name, cls in REMOTE_SERVED.items()})
    ro_repos = SimpleNamespace(**{name: cls(ro_ctx) for name, cls in REMOTE_SERVED.items()})
    state.transport = transport
    state.scope = scope
    state.ctx = ctx
    try:
        yield state, repos, ro_repos
    finally:
        transport.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_remote_registry_exports_all_protocols(remote_plane, no_sqlite):
    _state, repos, _ro = remote_plane
    expected = {
        "completions": CompletionRepository,
        "sessions": SessionRepository,
        "messages": MessageRepository,
        "runtime": SessionRuntimeRepository,
        "admissions": AdmissionRepository,
        "lineage": LineageRepository,
        "usage": UsageRepository,
        "usage_analytics": UsageAnalytics,
        "search": SessionSearch,
        "maintenance": SessionMaintenance,
    }
    assert set(REMOTE_SERVED.keys()) == set(expected.keys())
    full_protocols = {"completions", "runtime", "admissions", "lineage", "usage", "usage_analytics", "search", "maintenance"}
    for name, proto in expected.items():
        repo = getattr(repos, name)
        for attr in proto.__protocol_attrs__:
            assert callable(getattr(repo, attr)), f"{name}.{attr} is not callable"
        if name in full_protocols:
            assert isinstance(repo, proto), f"{name} does not satisfy {proto.__name__}"


def test_admissions_lifecycle_cursor_pagination_and_claim_witness(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    state.sessions["s1"] = _session_wire("s1", "work")
    epoch1 = repos.runtime.begin_epoch(instance_id="gw-1")

    # Gate refusal blocks fresh admit, never touches server.
    with pytest.raises(AuthorityRefusal) as exc_info:
        repos.admissions.admit(
            epoch=epoch1, principal_id="u1", session_id="s1", request_id="r-blocked",
            payload={"text": "hi"}, gate=GateRefusal("session_busy"),
        )
    assert exc_info.value.reason == "session_busy"

    # Admit + idempotent replay (replays bypass gate).
    rec1, created = repos.admissions.admit(
        epoch=epoch1, principal_id="u1", session_id="s1", request_id="r1", payload={"text": "first"},
    )
    assert created is True
    assert rec1.status is AdmissionStatus.QUEUED
    rec1_replay, created_again = repos.admissions.admit(
        epoch=epoch1, principal_id="u1", session_id="s1", request_id="r1",
        payload={"text": "first"}, gate=GateRefusal("session_busy"),
    )
    assert created_again is False
    assert rec1_replay.admission_id == rec1.admission_id

    # Admit two more to test cursor pagination across multiple pages.
    rec2, _ = repos.admissions.admit(
        epoch=epoch1, principal_id="u1", session_id="s1", request_id="r2", payload={"text": "second"},
    )
    rec3, _ = repos.admissions.admit(
        epoch=epoch1, principal_id="u1", session_id="s1", request_id="r3", payload={"text": "third"},
    )
    state.admission_page_size = 1
    assert repos.admissions.pending_targets(statuses=frozenset({"queued"})) == frozenset({"s1"})
    matched = repos.admissions.match(principal_id="u1")
    assert [m.admission_id for m in matched] == [rec1.admission_id, rec2.admission_id, rec3.admission_id]
    listed = repos.admissions.list(session_id="s1", pending_only=True)
    assert [m.admission_id for m in listed] == [rec1.admission_id, rec2.admission_id, rec3.admission_id]
    # Verify after_seq keyset pagination was actually sent on BOTH runtime and session admissions.
    rt_calls = [c for c in state.calls if c[1] == "/v1/runtime/admissions"]
    assert any("after_seq" in c[2] for c in rt_calls)
    sess_calls = [c for c in state.calls if c[1] == "/v1/sessions/s1/admissions"]
    assert any("after_seq" in c[2] for c in sess_calls)
    state.admission_page_size = 500

    # Claim returns queued_owner_epoch witness and transcript_mark; return_claim hits POST /return-claim.
    claimed = repos.admissions.claim(epoch=epoch1, session_id="s1")
    assert claimed is not None and claimed is not False
    assert claimed.admission_id == rec1.admission_id
    assert claimed.queued_owner_epoch == epoch1
    assert claimed.generation == 1
    returned = repos.admissions.return_claim(
        epoch=epoch1, admission_id=claimed.admission_id, generation=1, queued_owner_epoch=claimed.queued_owner_epoch,
    )
    assert returned.status is AdmissionStatus.QUEUED
    assert returned.generation is None
    assert state.sessions["s1"]["runtime_generation"] == 0
    return_calls = [c for c in state.calls if c[0] == "POST" and c[1] == f"/v1/admissions/{claimed.admission_id}/return-claim"]
    assert len(return_calls) == 1
    assert return_calls[0][3] == {
        "epoch": epoch1,
        "generation": 1,
        "queued_owner_epoch": claimed.queued_owner_epoch,
        "profile_name": "work",
    }
    # Idempotent re-call on an already-queued admission returns it unchanged.
    returned_again = repos.admissions.return_claim(
        epoch=epoch1, admission_id=claimed.admission_id, generation=1, queued_owner_epoch=claimed.queued_owner_epoch,
    )
    assert returned_again.status is AdmissionStatus.QUEUED

    # Re-claim, steer rec2 into it, revert steer, steer again, then settle with transfer.
    claimed2 = repos.admissions.claim(epoch=epoch1, session_id="s1")
    assert claimed2 is not None and claimed2 is not False
    steered, is_new = repos.admissions.steer(epoch=epoch1, admission_id=rec2.admission_id, generation=claimed2.generation)
    assert is_new is True and steered.outcome == "steering"
    assert repos.admissions.revert_steer(epoch=epoch1, admission_id=rec2.admission_id, generation=claimed2.generation) is True
    repos.admissions.steer(epoch=epoch1, admission_id=rec2.admission_id, generation=claimed2.generation)
    settled = repos.admissions.settle(
        epoch=epoch1,
        admission_id=claimed2.admission_id,
        generation=claimed2.generation,
        outcome="completed",
        result={"reply": "done"},
        transfers={rec2.admission_id: True},
    )
    assert settled.status is AdmissionStatus.TERMINAL and settled.outcome == "completed"
    res = repos.admissions.settled_result(admission_id=claimed2.admission_id)
    assert res is not None and res.result == {"reply": "done"}
    assert repos.admissions.get(admission_id=rec2.admission_id).outcome == "steered"

    # Recover marks foreign-epoch started admission unknown, resolve_unknown settles it.
    claimed3 = repos.admissions.claim(epoch=epoch1, session_id="s1")
    epoch2 = repos.runtime.begin_epoch(instance_id="gw-2")
    assert repos.admissions.recover(epoch=epoch2) == 1
    unknowns = repos.admissions.list_unknown()
    assert [u.admission_id for u in unknowns] == [claimed3.admission_id]
    resolved = repos.admissions.resolve_unknown(
        epoch=epoch2,
        admission_id=claimed3.admission_id,
        generation=claimed3.generation,
        captured=CapturedResult(outcome="interrupted", result={"note": "recovered"}),
    )
    assert resolved.status is AdmissionStatus.TERMINAL and resolved.outcome == "interrupted"


def test_runtime_mutations_generations_and_picks(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    state.sessions["s1"] = _session_wire("s1", "work", title="Old")
    epoch = repos.runtime.begin_epoch(instance_id="gw-1")
    assert repos.runtime.latest() == epoch

    # Fenced rename + archive + delete mutations.
    out = repos.runtime.mutate(
        epoch, principal_id="u1", session_id="s1", request_id="m1",
        expected_revision=0, command=Rename("Renamed"),
    )
    assert out.result["title"] == "Renamed" and out.result["revision"] == 1
    out2 = repos.runtime.mutate(
        epoch, principal_id="u1", session_id="s1", request_id="m2",
        expected_revision=1, command=Archive(True),
    )
    assert out2.gone is not None and out2.gone.reason == "archive"

    # Deferred pick round-trip + viewer close + first_generation + retired/receipt reads.
    repos.runtime.defer_model_pick(
        epoch, key="k", digest="d", session_id="s1",
        pick=DeferredPick(operation="model", principal_id="u1", request_id="r", payload={"model": "m2"}),
    )
    stored = repos.runtime.deferred_pick("s1")
    assert stored is not None and stored.pick["model_pick"]["model"] == "m2"
    repos.runtime.forget_deferred_pick("s1", stored=stored.stored)
    assert repos.runtime.deferred_pick("s1") is None

    repos.runtime.store_viewer_close(epoch, session_id="s1", record="rec-1")
    assert repos.runtime.viewer_close("s1") == "rec-1"
    assert repos.runtime.forget_viewer_close(epoch, session_id="s1", record="rec-1") is True

    pick = repos.runtime.first_generation(ApiGenerations("api-chat"))
    assert pick.generation == 0 and pick.row is None
    assert repos.runtime.retired_session("s1") is False
    assert repos.runtime.has_mutation_receipt("u1", "s1", "m1") is False

    out3 = repos.runtime.mutate(
        epoch, principal_id="u1", session_id="s1", request_id="m3",
        expected_revision=2, expected_generation=0, command=Delete(),
    )
    assert out3.gone is not None and "s1" in out3.gone.session_ids
    assert "s1" not in state.sessions


def test_lineage_compression_child_and_counters(remote_plane, no_sqlite):
    _state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("root"), source="cli", cwd="/repo", model="m1"))
    m1 = repos.messages.append(SessionId("root"), NewMessage(role="user", content="hello"))
    m2 = repos.messages.append(SessionId("root"), NewMessage(role="assistant", content="after watermark"))

    stamps = repos.lineage.publish_compression_child(
        SessionId("root"),
        CompressionChild(session_id=SessionId("child"), source="cli", model="m1"),
        [NewMessage(role="user", content="summary", compressed_summary=True)],
        watermark=m1,
        watermark_ceiling=m2,
    )
    assert len(stamps) == 1
    assert repos.lineage.tip(SessionId("root")) == SessionId("child")
    assert repos.lineage.chain(SessionId("root")) == (SessionId("root"), SessionId("child"))
    assert repos.lineage.lineage(SessionId("child")) == (SessionId("root"), SessionId("child"))
    assert repos.lineage.conversation_root(SessionId("child")) == SessionId("root")
    child_rec = repos.sessions.get(SessionId("child"))
    assert child_rec is not None and repos.lineage.is_compression_child(child_rec) is True
    assert repos.lineage.resolve_resume_target(SessionId("root")) == SessionId("child")
    assert repos.lineage.resume_lineage_ids(SessionId("child")) == (SessionId("root"), SessionId("child"))
    assert repos.lineage.current_segments([SessionId("root"), SessionId("child")]) == {
        SessionId("root"): SessionId("child"),
        SessionId("child"): SessionId("child"),
    }
    # Cloned tail message after watermark landed in child.
    child_rows = repos.messages.read_transcript(SessionId("child"))
    assert [r.content for r in child_rows] == ["summary", "after watermark"]

    # Compression counters round-trip through /compression-state.
    repos.lineage.set_compression_fallback_streak(SessionId("child"), 2)
    repos.lineage.set_compression_ineffective_count(SessionId("child"), 3)
    assert repos.lineage.increment_compression_overload_streak(SessionId("child")) == 1
    repos.lineage.set_compression_recovery_deadline(SessionId("child"), 1800000000.0)
    assert repos.lineage.compression_fallback_streak(SessionId("child")) == 2
    assert repos.lineage.compression_ineffective_count(SessionId("child")) == 3
    assert repos.lineage.compression_overload_streak(SessionId("child")) == 1
    assert repos.lineage.compression_recovery_deadline(SessionId("child")) == 1800000000.0
    assert repos.lineage.stamp_legacy_compression_chains() == 0

    # Orphaned compression reopen works when no child exists.
    repos.sessions.create(NewSession(session_id=SessionId("orphan"), source="cli"))
    repos.sessions.end(SessionId("orphan"), "compression")
    assert repos.lineage.reopen_orphaned_compression(SessionId("orphan")) is True
    assert repos.sessions.get(SessionId("orphan")).ended_at is None
    with pytest.raises(CompressionPublishRefused):
        repos.lineage.publish_compression_child(SessionId("missing"), CompressionChild(SessionId("c2"), "cli"), [])


def test_usage_and_analytics(remote_plane, no_sqlite):
    _state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("u1"), source="cli", model="claude-sonnet"))
    repos.messages.append(SessionId("u1"), NewMessage(role="user", content="hi"))
    repos.usage.queue_usage(
        SessionId("u1"),
        UsageDelta(
            tokens=TokenCounts(input_tokens=100, output_tokens=50, cache_read_tokens=20),
            api_call_count=2,
            estimated_cost_usd=0.05,
            route=BillingRoute(model="claude-sonnet", billing_provider="anthropic", billing_base_url="https://api.anthropic.com"),
            prompt_cache_clock='{"t":1}',
        ),
    )
    assert repos.usage.flush_usage() is True
    repos.usage.record_auxiliary_usage(
        SessionId("u1"), "compression", model="haiku", billing_provider="anthropic",
        tokens=TokenCounts(input_tokens=30, output_tokens=10), estimated_cost_usd=0.01,
    )

    totals = repos.usage.usage_totals(UsageTotalsQuery(min_message_count=1))
    assert totals.tokens == 150 and totals.cost_usd == pytest.approx(0.05)
    assert repos.usage.usage_counters()["input_tokens"] == 99
    route = repos.usage.recent_route(SessionId("u1"))
    assert route is not None and route.route.billing_provider == "anthropic" and route.api_call_count == 2
    aux = repos.usage.auxiliary_usage_by_task(SessionId("u1"))
    assert aux["compression"].tokens.input_tokens == 30
    clock = repos.usage.prompt_cache_clock(SessionId("u1"))
    assert clock is not None and clock.clock == '{"t":1}'

    # Analytics reads
    assert len(repos.usage_analytics.daily_usage(started_after=0.0)) == 1
    by_model = repos.usage_analytics.session_usage_by_model(started_after=0.0)
    assert by_model[0]["model"] == "claude-sonnet" and by_model[0]["input_tokens"] == 100
    agg = repos.usage_analytics.session_usage_totals(started_after=0.0)
    assert agg["total_input"] == 100 and agg["total_sessions"] == 1
    assert repos.usage_analytics.auxiliary_usage_by_model_task(started_after=0.0)[0]["task"] == "compression"
    assert repos.usage_analytics.insight_sessions(started_since=0.0)[0]["id"] == "u1"


def test_search_and_maintenance(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("s-search"), source="cli", cwd="/ws/proj"))
    repos.messages.append(SessionId("s-search"), NewMessage(role="user", content="needle in haystack"))

    hits = repos.search.search_messages("needle", sort=SearchSort.NEWEST, fields=("id", "session_id", "role", "snippet"))
    assert len(hits) == 1
    assert hits[0].session_id == SessionId("s-search")
    assert hits[0].message_id == MessageId(1)
    assert hits[0].source is None  # omitted by fields projection
    assert repos.search.rebuild_search_index() == 0
    assert repos.search.search_index_rebuild_status() is None
    assert repos.search.retry_deferred_search_recovery() is False
    assert repos.search.any_term_query("alpha beta") == "alpha OR beta"
    with pytest.raises(TypeError):
        repos.search.search_messages("needle", fields="session_id")
    with pytest.raises(ValueError):
        repos.search.search_messages("needle", fields=("bogus",))

    # Maintenance prune + auto-archive + worktree probes.
    old_ts = time.time() - 120 * 86400
    state.sessions["old-ended"] = _session_wire(
        "old-ended", "work", started_at=old_ts, last_activity_at=old_ts, ended_at=old_ts,
    )
    cands = repos.maintenance.list_prune_candidates(older_than_days=90, whole_lineages=True)
    assert [c.session_id for c in cands] == [SessionId("old-ended")]
    pruned = repos.maintenance.prune_sessions(older_than_days=90, media_root="/unused")
    assert pruned.count == 1 and pruned.deleted_ids == (SessionId("old-ended"),)
    assert "old-ended" not in state.sessions

    assert repos.maintenance.auto_archive_lineage(SessionId("s-search")) is True
    assert repos.sessions.get(SessionId("s-search")).archived is True
    assert repos.maintenance.retained_tree_is_live("/ws/proj") is True
    assert repos.maintenance.tree_served_sessions("/ws/proj").served is True


def test_extended_sessions_and_messages_verbs(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    repos.sessions.create(
        NewSession(session_id=SessionId("s1"), source="local", cwd="/repo", session_key="agent:main:s1"),
    )
    # update_model with full route + set_read(False) + reopen + model_config + titles.
    repos.sessions.update_model(
        SessionId("s1"), "gpt-5", provider="openai", base_url="https://api.openai.com/v1", api_mode="responses",
    )
    rec = repos.sessions.get(SessionId("s1"))
    assert rec.model == "gpt-5" and rec.billing_provider == "openai"
    assert rec.model_config["gateway_runtime"]["api_mode"] == "responses"

    assert repos.sessions.set_read(SessionId("s1"), True) is True
    assert repos.sessions.set_read(SessionId("s1"), False) is True
    assert repos.sessions.summary(SessionId("s1")).unread is True

    repos.sessions.end(SessionId("s1"), "user_close")
    assert repos.sessions.get(SessionId("s1")).ended_at is not None
    repos.sessions.reopen(SessionId("s1"))
    assert repos.sessions.get(SessionId("s1")).ended_at is None

    repos.sessions.set_title(SessionId("s1"), "Project Alpha")
    assert repos.sessions.get_by_title("Project Alpha").session_id == SessionId("s1")
    assert repos.sessions.resolve_by_title("Project Alpha") == SessionId("s1")
    assert repos.sessions.next_title_in_lineage("Project Alpha") == "Project Alpha #2"

    repos.sessions.patch_model_config(SessionId("s1"), {"flag_a": True, "nested": {"x": 1}})
    assert repos.sessions.get_model_config_value(SessionId("s1"), "flag_a") is True
    assert repos.sessions.session_ids_with_model_config_key("flag_a") == (SessionId("s1"),)

    repos.sessions.touch_activity(SessionId("s1"), description="working", provenance="agent.compression")
    repos.sessions.clear_activity_labels(SessionId("s1"))
    assert repos.sessions.get(SessionId("s1")).last_activity_description is None
    assert repos.sessions.backfill_session_owners() == 0

    # list_sessions client-side filters + search_by_id + count_by_source + empty + delete_many + cron.
    assert len(repos.sessions.list_sessions(SessionQuery(session_key="agent:main:s1", workspace_key="/repo"))) == 1
    assert len(repos.sessions.list_sessions(SessionQuery(search_text="alpha"))) == 1
    assert len(repos.sessions.search_by_id("s1")) == 1
    assert repos.sessions.count_by_source()["local"] == 1

    repos.sessions.create(NewSession(session_id=SessionId("cron_job42_20261201_120000"), source="cron"))
    ident = repos.sessions.cron_run_identity(SessionId("cron_job42_20261201_120000"))
    assert ident is not None and ident.cron_job_id == "job42"
    runs = repos.sessions.list_cron_job_runs("job42")
    assert len(runs) == 1 and runs[0].cron_job_id == "job42"

    state.sessions["empty-1"] = _session_wire("empty-1", "work", ended_at=STAMP, message_count=0)
    assert repos.sessions.count_empty() == 1
    assert repos.sessions.delete_empty(media_root="/unused") == (SessionId("empty-1"),)
    outcome = repos.sessions.delete_many([SessionId("cron_job42_20261201_120000")], media_root="/unused")
    assert outcome.deleted == 1

    # Messages: turn_lease_holder fence -> 409 turn_lease_lost maps to TurnLeaseLost!
    state.lease_holders["s1"] = "holder-a"
    mid1 = repos.messages.append(SessionId("s1"), NewMessage(role="user", content="hello"), turn_lease_holder="holder-a")
    assert mid1 == MessageId(1)
    with pytest.raises(TurnLeaseLost):
        repos.messages.append(SessionId("s1"), NewMessage(role="user", content="steal"), turn_lease_holder="holder-b")
    state.lease_holders.clear()

    # Batch append, DISPLAY dedupe, read_conversation, watermarks, timeline, prompt_page, events, PR hits.
    batch = repos.messages.append_batch(
        SessionId("s1"),
        [
            NewMessage(role="assistant", content="hi back"),
            NewMessage(role="tool", content="Opened https://github.com/org/repo/pull/123", tool_name="gh"),
        ],
    )
    assert batch.inserted == 2
    assert repos.messages.active_watermark(SessionId("s1")).last_active == batch.outcomes[-1].id
    assert len(repos.messages.active_message_ids(SessionId("s1"))) == 3
    assert repos.messages.latest_conversation_role(SessionId("s1")) == "tool"
    assert repos.messages.message_role(SessionId("s1"), MessageId(1)) == "user"
    assert repos.messages.count_all() == 3
    assert len(repos.messages.read_transcript(SessionId("s1"), TranscriptRead(view=TranscriptView.DISPLAY))) == 3
    conv = repos.messages.read_conversation(SessionId("s1"), ConversationRequest(include_row_ids=True))
    assert len(conv) == 3 and conv[0].row_id == MessageId(1)
    assert repos.messages.transcript_cursor_state(SessionId("s1"), MessageId(2), [SessionId("s1")]) == (2, 0, 0)
    assert len(repos.messages.find_pr_url_hits([SessionId("s1")])) == 1

    tl = repos.messages.read_session_timeline(SessionId("s1"))
    assert tl.total == 1 and tl.entries[0].row_id == MessageId(1)
    page = repos.messages.read_prompt_page(SessionId("s1"), MessageId(1))
    assert page is not None and page.returned == 3

    state.events.append({"id": 7, "session_id": "s1", "event_kind": "card.notice", "payload": {"content": "ok"}, "timestamp": STAMP_EPOCH})
    evts = repos.messages.session_events(SessionId("s1"))
    assert len(evts) == 1 and evts[0].id == 7

    # Deduplicated completion note + delegation delivery.
    c1 = repos.messages.append_completion_note(SessionId("s1"), "adm-1", "done", "notice", {})
    c2 = repos.messages.append_completion_note(SessionId("s1"), "adm-1", "done", "notice", {})
    assert c1 == c2
    d1 = repos.messages.append_delegation_delivery(SessionId("s1"), DelegationDelivery("res", {"delegation_id": "d-1"}))
    d2 = repos.messages.append_delegation_delivery(SessionId("s1"), DelegationDelivery("res", {"delegation_id": "d-1"}))
    assert d1 == d2

    # Cooldown + compact + replace + clear + assert_resume_safe.
    repos.messages.record_compression_cooldown(SessionId("s1"), 1900000000.0, "err")
    assert repos.messages.read_compression_cooldown(SessionId("s1"), 1800000000.0).until == 1900000000.0
    repos.messages.clear_compression_cooldown(SessionId("s1"))
    assert repos.messages.read_compression_cooldown(SessionId("s1"), 1800000000.0) is None

    with pytest.raises(ResumeTooLarge):
        repos.messages.assert_resume_safe(SessionId("s1"), max_messages=1)

    epoch = repos.runtime.begin_epoch(instance_id="gw-1")
    assert epoch >= 1
    comp = repos.messages.compact(
        SessionId("s1"), [NewMessage(role="user", content="compacted", compressed_summary=True)],
        watermark=Watermark(last_active=d1),
    )
    assert comp.active_count == 1
    rep = repos.messages.replace_transcript(
        SessionId("s1"), [NewMessage(role="user", content="fresh")], ReplaceMode.ARCHIVE_DROPPED,
    )
    assert len(rep.rows) == 1
    assert repos.messages.rewrite_pruned_rows(SessionId("s1"), []).rewritten == 0
    repos.messages.clear_transcript(SessionId("s1"))
    assert repos.messages.active_watermark(SessionId("s1")).last_active is None
    with pytest.raises(SessionRowMissing):
        repos.messages.append(SessionId("missing"), NewMessage(role="user", content="x"))


def test_turn_lease_cp_sync_pre_creation_and_turn_lease_lost(remote_plane):
    state, _repos, _ro = remote_plane
    state.enforce_turn_lease_strict = True
    backend = AuroraBackend(transport=state.transport)
    try:
        store = backend.open(state.scope)

        # 1. Pre-creation acquire gets 404 from CP -> held locally & marked pending CP sync.
        assert store.coordination.try_acquire_turn_lease(session_id=SessionId("new-s"), holder="h1", ttl_seconds=60.0) is True
        assert store.coordination.try_acquire_turn_lease(session_id=SessionId("new-s"), holder="h2", ttl_seconds=60.0) is False
        exp_local = store.coordination.turn_lease_expires_at(session_id=SessionId("new-s"), holder="h1")
        assert exp_local is not None and exp_local > time.time()
        assert store.coordination.refresh_turn_lease(session_id=SessionId("new-s"), holder="h1", ttl_seconds=120.0) is True
        assert "new-s" not in state.turn_leases

        # 2. sessions.create immediately syncs the pending lease to CP before any message append.
        store.sessions.create(NewSession(session_id=SessionId("new-s"), source="cli"))
        assert state.turn_leases["new-s"]["holder"] == "h1"
        mid = store.messages.append(SessionId("new-s"), NewMessage(role="user", content="synced"), turn_lease_holder="h1")
        assert mid == MessageId(1)

        # 3. Foreign holder gets 409 turn_lease_lost -> TurnLeaseLost; raw 409 Conflict also -> TurnLeaseLost.
        with pytest.raises(TurnLeaseLost):
            store.messages.append(SessionId("new-s"), NewMessage(role="user", content="bad"), turn_lease_holder="h2")
        state.raw_conflict_on_lease = True
        with pytest.raises(TurnLeaseLost):
            store.messages.append(SessionId("new-s"), NewMessage(role="user", content="raw"), turn_lease_holder="h1")
        state.raw_conflict_on_lease = False

        # 4. CP refresh, expires_at read, contention, and release hit exact turn-lease routes.
        assert store.coordination.try_acquire_turn_lease(session_id=SessionId("new-s"), holder="h2", ttl_seconds=60.0) is False
        exp_cp = store.coordination.turn_lease_expires_at(session_id=SessionId("new-s"), holder="h1")
        assert exp_cp is not None
        assert store.coordination.refresh_turn_lease(session_id=SessionId("new-s"), holder="h1", ttl_seconds=240.0) is True
        assert store.coordination.turn_lease_expires_at(session_id=SessionId("new-s"), holder="h1") > exp_cp
        store.coordination.release_turn_lease(session_id=SessionId("new-s"), holder="h1")
        assert "new-s" not in state.turn_leases
        assert store.coordination.turn_lease_expires_at(session_id=SessionId("new-s"), holder="h1") is None

        # 5. Pre-creation lease synced on first _post_message when session was created externally.
        assert store.coordination.try_acquire_turn_lease(session_id=SessionId("ext-s"), holder="h-ext", ttl_seconds=90.0) is True
        state.sessions["ext-s"] = _session_wire("ext-s", "work")
        mid_ext = store.messages.append(SessionId("ext-s"), NewMessage(role="user", content="hi"), turn_lease_holder="h-ext")
        assert mid_ext == MessageId(2)
        assert state.turn_leases["ext-s"]["holder"] == "h-ext"
        store.coordination.release_turn_lease(session_id=SessionId("ext-s"), holder="h-ext")
    finally:
        backend.close()


def test_atomic_compact_and_transcript_view_query_params(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("c1"), source="cli"))
    m1 = repos.messages.append(SessionId("c1"), NewMessage(role="user", content="old-1", message_uid="u-1"))
    m2 = repos.messages.append(SessionId("c1"), NewMessage(role="assistant", content="old-2", message_uid="u-2"))
    m3 = repos.messages.append(SessionId("c1"), NewMessage(role="user", content="carried-tail", message_uid="u-3"))
    repos.messages.append(SessionId("c1"), NewMessage(role="user", content="concurrent-after-wm", message_uid="u-4"))

    calls_before = len(state.calls)
    res = repos.messages.compact(
        SessionId("c1"),
        [
            NewMessage(role="user", content="summary", compressed_summary=True, message_uid="u-sum"),
            NewMessage(role="user", content="carried-tail", message_uid="u-3-new", repair_target=m3),
        ],
        watermark=Watermark(last_active=m3),
        carried_tail_count=1,
        carried=(HeldMessage(role="user", content="carried-tail", row_id=m3),),
        coverage=HeldCoverage(covered_ids=(m1, m2, m3)),
        model_config_patch={"compact_marker": "v1"},
    )
    compact_calls = state.calls[calls_before:]
    assert len(compact_calls) == 1
    assert compact_calls[0][0] == "POST" and compact_calls[0][1] == "/v1/sessions/c1/compact"
    req_body = compact_calls[0][3]
    assert req_body["watermark"] == int(m3)
    assert req_body["tail_count"] == 1
    assert req_body["rewind_ids"] == [int(m3)]
    assert req_body["covered_ids"] == [int(m1), int(m2), int(m3)]
    assert req_body["model_config_patch"] == {"compact_marker": "v1"}
    assert req_body["profile_name"] == "work"
    assert res.active_count == 3  # 2 compacted messages + 1 cloned concurrent tail (m4)
    assert len(res.rows) == 2
    assert repos.sessions.get_model_config_value(SessionId("c1"), "compact_marker") == "v1"

    # ACTIVE view omits include_compacted and include_inactive -> only active generation.
    state.calls.clear()
    active = repos.messages.read_transcript(SessionId("c1"), TranscriptRead(view=TranscriptView.ACTIVE))
    assert [r.content for r in active] == ["summary", "carried-tail", "concurrent-after-wm"]
    active_q = next(c[2] for c in state.calls if c[1] == "/v1/sessions/c1/messages")
    assert "include_compacted" not in active_q and "include_inactive" not in active_q

    # DISPLAY view passes include_compacted=true (not include_inactive) -> archived + active, excluding rewound.
    state.calls.clear()
    display = repos.messages.read_transcript(SessionId("c1"), TranscriptRead(view=TranscriptView.DISPLAY))
    display_q = next(c[2] for c in state.calls if c[1] == "/v1/sessions/c1/messages")
    assert display_q.get("include_compacted") == "true"
    assert "include_inactive" not in display_q
    assert [r.content for r in display] == ["old-1", "old-2", "summary", "carried-tail", "concurrent-after-wm"]
    assert display[0].visibility is RowVisibility.COMPACTION_ARCHIVED
    assert display[1].visibility is RowVisibility.COMPACTION_ARCHIVED

    # ALL view passes BOTH include_compacted=true and include_inactive=true -> active + compacted + rewound.
    state.calls.clear()
    all_rows = repos.messages.read_transcript(SessionId("c1"), TranscriptRead(view=TranscriptView.ALL))
    all_q = next(c[2] for c in state.calls if c[1] == "/v1/sessions/c1/messages")
    assert all_q.get("include_compacted") == "true"
    assert all_q.get("include_inactive") == "true"
    assert len(all_rows) == 7  # 2 archived + 2 rewound (m3, m4) + 3 new active
    assert any(r.visibility is RowVisibility.REWOUND for r in all_rows)
    assert any(r.visibility is RowVisibility.COMPACTION_ARCHIVED for r in all_rows)


def test_commit_chat_pick_and_refreshed_policy_mutate_real_columns(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("p1"), source="telegram", model="m0"))
    repos.messages.append(SessionId("p1"), NewMessage(role="user", content="keep me"))
    epoch = repos.runtime.begin_epoch(instance_id="gw-1")

    # commit_chat_pick hits POST /v1/sessions/p1/mutate and bumps real runtime_revision.
    pick_params = ChatPickParams(
        request_id="req-pick-1",
        operation="model",
        payload={"model": "gpt-5", "provider": "openai"},
        expected_revision=0,
        expected_generation=0,
    )
    committed = repos.runtime.commit_chat_pick(
        epoch,
        key="gateway.mutation.v1.abc",
        digest="dig-1",
        session_id="p1",
        params=pick_params,
        result={"session_id": "p1", "operation": "model", "model": "gpt-5", "provider": "openai", "execution_generation": 0},
    )
    assert committed["revision"] == 1
    assert state.sessions["p1"]["runtime_revision"] == 1
    assert repos.sessions.get(SessionId("p1")).runtime_revision == 1
    assert "runtime_revision" not in state.sessions["p1"]["metadata"]
    assert state.sessions["p1"]["model"] == "gpt-5"

    # Exact retry replays idempotently; stale revision refuses.
    replayed = repos.runtime.commit_chat_pick(
        epoch,
        key="gateway.mutation.v1.abc",
        digest="dig-1",
        session_id="p1",
        params=pick_params,
        result={"session_id": "p1", "operation": "model", "model": "gpt-5", "provider": "openai", "execution_generation": 0},
    )
    assert replayed["revision"] == 1
    with pytest.raises(AuthorityRefusal) as stale_exc:
        repos.runtime.commit_chat_pick(
            epoch,
            key="gateway.mutation.v1.other",
            digest="dig-2",
            session_id="p1",
            params=ChatPickParams(
                request_id="req-pick-2",
                operation="reasoning",
                payload={"effort": "high"},
                expected_revision=0,
                expected_generation=0,
            ),
            result={"session_id": "p1", "operation": "reasoning", "effort": "high"},
        )
    assert stale_exc.value.reason == "revision_conflict"

    # commit_refreshed_policy bumps real runtime_generation without archiving active messages.
    new_gen = repos.runtime.commit_refreshed_policy(
        epoch,
        session_id="p1",
        old={"model": "m0"},
        new={"model": "gpt-5", "cwd": "/repo"},
        generation=0,
    )
    assert new_gen == 1
    assert state.sessions["p1"]["runtime_generation"] == 1
    assert repos.sessions.get(SessionId("p1")).runtime_generation == 1
    assert "runtime_generation" not in state.sessions["p1"]["metadata"]
    assert state.sessions["p1"]["metadata"]["_frozen_policy"] == {"model": "gpt-5", "cwd": "/repo"}
    assert [r.content for r in repos.messages.read_transcript(SessionId("p1"))] == ["keep me"]

    # Stale generation refuses with revision_conflict.
    with pytest.raises(AuthorityRefusal) as gen_exc:
        repos.runtime.commit_refreshed_policy(
            epoch, session_id="p1", old={"model": "gpt-5", "cwd": "/repo"}, new={"model": "m2"}, generation=0,
        )
    assert gen_exc.value.reason == "revision_conflict"


def test_search_messages_keyset_pagination_and_wal_mode(remote_plane, tmp_path):
    state, repos, _ro = remote_plane
    repos.sessions.create(NewSession(session_id=SessionId("sp1"), source="cli"))
    repos.messages.append(SessionId("sp1"), NewMessage(role="user", content="alpha needle 1"))
    repos.messages.append(SessionId("sp1"), NewMessage(role="user", content="alpha needle 2"))
    repos.messages.append(SessionId("sp1"), NewMessage(role="user", content="alpha needle 3"))

    state.calls.clear()
    state.search_page_size = 1
    hits = repos.search.search_messages("needle", limit=3, sort=SearchSort.NEWEST)
    assert [int(h.message_id) for h in hits] == [3, 2, 1]
    search_calls = [c for c in state.calls if c[1] == "/v1/sessions/search"]
    assert len(search_calls) == 3
    assert all("page_size" in c[2] for c in search_calls)
    assert [c[2].get("before_id") for c in search_calls] == [None, "3", "2"]

    # LocalCoordination.write also enables WAL journal mode on aurora-coordination.db.
    import sqlite3

    local = LocalCoordination(tmp_path / "wal-check", read_only=False)
    coord = AuroraCoordination(local)
    assert coord.try_acquire_turn_lease(session_id=SessionId("s-wal"), holder="h-wal") is True
    with sqlite3.connect(local.path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    local.close()


def test_lineage_and_resume_isolate_card_working_and_non_continuation_children(remote_plane, no_sqlite):
    state, repos, _ro = remote_plane
    owner = SessionId("owner")
    repos.sessions.create(NewSession(session_id=owner, source="cli"))
    repos.sessions.end(owner, "compression")

    non_cont_specs = [
        ("card_sess_t_1", "kanban", {"session_role": "card_working_session", "parent_edge_kind": "card_working_session"}),
        ("kanban-child", "kanban", {}),
        ("oneshot-child", "oneshot", {}),
        ("cron-child", "cron", {}),
        ("subagent-child", "subagent", {}),
        ("tool-child", "tool", {}),
        ("role-only-child", "cli", {"session_role": "card_working_session"}),
        ("edge-only-child", "cli", {"parent_edge_kind": "branch"}),
    ]
    for sid, source, model_config in non_cont_specs:
        repos.sessions.create(
            NewSession(
                session_id=SessionId(sid),
                source=source,
                parent_session_id=owner,
                model_config=model_config or None,
            )
        )

    assert repos.lineage.tip(owner) == owner
    assert repos.lineage.chain(owner) == (owner,)
    assert repos.lineage.resolve_resume_target(owner) == owner
    assert repos.lineage.resume_lineage_ids(owner) == (owner,)
    assert [e.session_id for e in repos.sessions.descendants(owner)] == [owner]

    for sid, _source, _mc in non_cont_specs:
        child_id = SessionId(sid)
        child_rec = repos.sessions.get(child_id)
        assert child_rec is not None
        assert repos.lineage.is_compression_child(child_rec) is False
        assert repos.lineage.resume_lineage_ids(child_id) == (child_id,)

    # Defense-in-depth: even if a stale CP returns card_sess_* in /latest-descendant,
    # client-side guards truncate/reject it before returning for a non-card session.
    state.latest_descendant_overrides["owner"] = {
        "requested_session_id": "owner",
        "session_id": "card_sess_t_1",
        "path": ["owner", "card_sess_t_1"],
        "changed": True,
    }
    assert repos.lineage.tip(owner) == owner
    assert repos.lineage.chain(owner) == (owner,)
    assert repos.lineage.resolve_resume_target(owner) == owner
    assert [e.session_id for e in repos.sessions.descendants(owner)] == [owner]

    owner_cont = SessionId("owner-cont")
    repos.sessions.create(NewSession(session_id=owner_cont, source="cli", parent_session_id=owner))
    state.latest_descendant_overrides["owner"] = {
        "requested_session_id": "owner",
        "session_id": "card_sess_t_1",
        "path": ["owner", "owner-cont", "card_sess_t_1"],
        "changed": True,
    }
    assert repos.lineage.tip(owner) == owner_cont
    assert repos.lineage.chain(owner) == (owner, owner_cont)
    assert repos.lineage.resolve_resume_target(owner) == owner_cont
    assert [e.session_id for e in repos.sessions.descendants(owner)] == [owner, owner_cont]

    state.latest_descendant_overrides["owner"] = {
        "requested_session_id": "owner",
        "session_id": "card_sess_t_1",
        "changed": True,
    }
    assert repos.lineage.tip(owner) == owner
    assert repos.lineage.chain(owner) == (owner,)
    assert repos.lineage.resolve_resume_target(owner) == owner

    # Starting from a card_sess_* session itself preserves its own card_sess_* continuation path.
    card_one = SessionId("card_sess_t_1")
    card_two = SessionId("card_sess_t_2")
    state.latest_descendant_overrides["card_sess_t_1"] = {
        "requested_session_id": "card_sess_t_1",
        "session_id": "card_sess_t_2",
        "path": ["card_sess_t_1", "card_sess_t_2"],
        "changed": True,
    }
    assert repos.lineage.tip(card_one) == card_two
    assert repos.lineage.chain(card_one) == (card_one, card_two)
    assert repos.lineage.resolve_resume_target(card_one) == card_two


def test_is_kanban_owned_isolates_owner_and_preserves_worker_compression(remote_plane, no_sqlite):
    _state, repos, _ro = remote_plane
    owner = SessionId("owner")
    repos.sessions.create(NewSession(session_id=owner, source="cli"))
    repos.sessions.end(owner, "compression")
    card_sess = SessionId("card_sess_t_99")
    repos.sessions.create(
        NewSession(
            session_id=card_sess,
            source="kanban",
            parent_session_id=owner,
            model_config={"session_role": "card_working_session", "parent_edge_kind": "card_working_session"},
        )
    )

    kb_root = SessionId("kb-root")
    kb_tip = SessionId("kb-tip")
    repos.sessions.create(NewSession(session_id=kb_root, source="kanban"))
    repos.sessions.end(kb_root, "compression")
    repos.sessions.create(NewSession(session_id=kb_tip, source="cli", parent_session_id=kb_root))

    assert repos.sessions.is_kanban_owned(owner) is False
    assert repos.sessions.is_kanban_owned(card_sess) is True
    assert repos.sessions.is_kanban_owned(kb_root) is True
    assert repos.sessions.is_kanban_owned(kb_tip) is True
    kb_tip_rec = repos.sessions.get(kb_tip)
    assert kb_tip_rec is not None
    assert repos.lineage.is_compression_child(kb_tip_rec) is True
    assert repos.lineage.resume_lineage_ids(kb_tip) == (kb_root, kb_tip)