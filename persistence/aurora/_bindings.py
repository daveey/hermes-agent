"""Host-local ``SessionBindingRepository`` on ``aurora-coordination.db``.

Stores local creation receipts, API route bindings, declared conversation keys, local lineages
and reset targets in ``state_meta``, ``gateway_routing`` and ``binding_targets`` with strictly
NO ``sessions`` table and NO foreign keys to ``sessions``.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from session_rules.legacy_local import binding_names
from session_rules.local_create import same_create_retry

from ..authority.admissions import AdmissionGate, raise_gate
from ..authority.bindings import (
    ApiBinding,
    BindingMarks,
    LegacyAdoptionScan,
    LocalLineage,
    NewApiBinding,
    NewSessionBinding,
    ReservedBinding,
    SessionBinding,
    api_generation_id,
    local_session_id,
)
from ..authority.vocabulary import OwnerRule
from ..core.canonical import canonical_json
from ..core.errors import AuthorityRefusal
from ..core.identity import JsonValue, SessionId
from ..sqlite.authority._binding_history import BINDING_PREFIX
from ..sqlite.authority._local import binding_record
from ..sqlite.authority._runtime_retirement import keep_passed_fences
from ..sqlite.authority.bindings import _new_receipt
from ..sqlite.conversation._store.local import (
    API_BINDING_PREFIX,
    API_DECLARED_PREFIX,
    POLICY_PREFIX,
    _policy_target,
)
from ..sqlite.conversation._store.local_migration import LEGACY_PREFIX
from ..sqlite.conversation._store.retirement import RETIRED_PREFIX, VIEWER_CLOSE_PREFIX
from ..sqlite.authority._local import _row_cwd
from ._base import Context
from ._transport import quote
from ._local import (
    LocalCoordination,
    ensure_routing_table,
    ensure_runtime_epoch_table,
    ensure_state_meta_table,
    table_exists,
)

if TYPE_CHECKING:
    from ._worker_graph_coordination import WorkerGraphCoordination


__all__ = ["AuroraBindings", "ensure_binding_tables"]


def _decode_coordination_meta_value(raw: str) -> str:
    """Unwrap one JSON string layer from legacy ``coordination(namespace='state_meta')`` rows."""
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    return decoded if isinstance(decoded, str) else raw


def ensure_binding_tables(conn: sqlite3.Connection) -> None:
    ensure_state_meta_table(conn)
    ensure_routing_table(conn)
    ensure_runtime_epoch_table(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS binding_targets (
            session_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            source TEXT NOT NULL,
            route TEXT,
            title TEXT,
            parent_session_id TEXT,
            started_at REAL NOT NULL,
            ended_at REAL,
            end_reason TEXT
        )"""
    )


def _encode_json(value: Any) -> str:
    try:
        return canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise AuthorityRefusal("invalid_params") from exc


def _legacy_record_payload(
    *, session_id: str, profile_id: str, principal_id: str, legacy_session_id: str,
) -> dict[str, str]:
    return {
        "session_id": session_id,
        "profile_id": profile_id,
        "principal_id": principal_id,
        "legacy_session_id": legacy_session_id,
    }


def _legacy_record_matches(
    raw: Any,
    *,
    session_id: str,
    profile_id: str,
    principal_id: str,
    legacy_session_id: str,
) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    if raw == session_id:
        return True
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return parsed == _legacy_record_payload(
        session_id=session_id,
        profile_id=profile_id,
        principal_id=principal_id,
        legacy_session_id=legacy_session_id,
    )


def _lineage_owner_conn(conn: sqlite3.Connection, session_id: str) -> str:
    if table_exists(conn, "binding_targets"):
        row = conn.execute(
            "SELECT owner_id FROM binding_targets WHERE session_id = ?", (session_id,),
        ).fetchone()
        if row is not None and row[0]:
            owner = str(row[0])
            if owner == session_id:
                return session_id
            if table_exists(conn, "state_meta"):
                saved = conn.execute(
                    "SELECT value FROM state_meta WHERE key = ?", (POLICY_PREFIX + owner,),
                ).fetchone()
                try:
                    lineage = json.loads(saved[0]).get("lineage") if saved else None
                except (ValueError, TypeError, AttributeError):
                    lineage = None
                if isinstance(lineage, list) and session_id in lineage:
                    return owner
    if table_exists(conn, "state_meta"):
        for key, raw in conn.execute(
            "SELECT key, value FROM state_meta WHERE key GLOB ?", (POLICY_PREFIX + "*",),
        ).fetchall():
            try:
                receipt = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(receipt, dict):
                continue
            lineage = receipt.get("lineage")
            if isinstance(lineage, list) and session_id in lineage:
                return key[len(POLICY_PREFIX):]
    return session_id


class AuroraBindings:
    """Host-local creation receipts, API bindings and lineage tracking on ``aurora-coordination.db``."""

    def __init__(self, local: LocalCoordination | WorkerGraphCoordination, ctx: Optional[Context] = None) -> None:
        self._local = local
        self._ctx = ctx

    def _check_aurora_session_ownership(self, session_id: str) -> bool:
        """Verify write permission and profile ownership before mutating local coordination state.

        Returns True if the session row already exists in Aurora for this profile, False if absent.
        """
        if self._ctx is None:
            return False
        self._ctx.require_writable()
        existing = self._ctx.transport.request("GET", f"/v1/sessions/{quote(session_id)}")
        row = (existing or {}).get("session") if isinstance(existing, dict) else None
        if isinstance(row, dict) and str(row.get("id")) == session_id:
            if row.get("profile_name") != self._ctx.profile:
                raise AuthorityRefusal("permission_denied", detail="session belongs to another profile")
            return True
        return False

    def _ensure_aurora_session(
        self,
        *,
        session_id: str,
        receipt: Mapping[str, Any],
        entry: Mapping[str, Any],
        created_source: Optional[str] = None,
    ) -> bool:
        """Persist the reserved session row in Aurora if absent. Returns True when newly created."""
        if self._ctx is None:
            return False
        if self._check_aurora_session_ownership(session_id):
            return False
        try:
            started_at = datetime.fromisoformat(str(entry["created_at"])).timestamp()
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthorityRefusal("storage_unavailable") from exc
        policy = receipt.get("policy") or {}
        origin = entry.get("origin") or {}
        cwd = _row_cwd(policy) if "cwd" in policy else None
        metadata: dict[str, Any] = {
            "created_source": created_source or policy.get("source"),
            "user_id": receipt.get("principal_id"),
            "session_key": receipt.get("route"),
            "chat_id": origin.get("chat_id"),
            "chat_type": "dm",
            "origin": dict(origin) if isinstance(origin, Mapping) else None,
        }
        body: dict[str, Any] = {
            "source": policy.get("source"),
            "profile_name": self._ctx.profile,
            "model": policy.get("model"),
            "cwd": cwd,
            "started_at": started_at,
            "metadata": {k: v for k, v in metadata.items() if v is not None},
        }
        self._ctx.transport.request(
            "PUT",
            f"/v1/sessions/{quote(session_id)}",
            body={k: v for k, v in body.items() if v is not None},
            entity_id=session_id,
        )
        return True

    # ── writes ──────────────────────────────────────────────────────────────

    def reserve(
        self,
        *,
        epoch: int,
        binding: NewSessionBinding,
        client_request: Mapping[str, JsonValue] | None = None,
        owner: OwnerRule | None,
    ) -> ReservedBinding:
        del owner
        request: dict[str, Any]
        if client_request is None:
            if binding.policy.get("client_env_json") is not None:
                raise AuthorityRefusal("invalid_params")
            request = {}
        else:
            request = dict(client_request)
        raw_receipt = _new_receipt(binding)
        encoded = _encode_json(raw_receipt)
        receipt = json.loads(encoded)
        sid, route = receipt["session_id"], receipt["route"]
        key = POLICY_PREFIX + sid

        def _do(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            self._local.check_epoch(conn, epoch, write=True)
            old = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
            if old is not None:
                try:
                    saved = json.loads(old[0])
                    same = all(
                        saved[k] == receipt[k]
                        for k in ("profile_id", "principal_id", "request_id", "session_id", "route")
                    )
                    same = same and same_create_retry(saved["policy"], receipt["policy"]["request_json"], request)
                except (ValueError, TypeError, KeyError) as exc:
                    raise AuthorityRefusal("storage_unavailable") from exc
                if not same:
                    raise AuthorityRefusal("invalid_params")
                return saved, False
            if conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (RETIRED_PREFIX + sid,)).fetchone():
                raise AuthorityRefusal("not_found")
            if (
                "legacy_session_id" not in receipt
                and conn.execute("SELECT 1 FROM binding_targets WHERE session_id = ?", (sid,)).fetchone()
            ):
                raise AuthorityRefusal("storage_unavailable")
            if conn.execute("SELECT 1 FROM gateway_routing WHERE scope = '' AND session_key = ?", (route,)).fetchone():
                raise AuthorityRefusal("admission_conflict")
            if "legacy_session_id" in receipt:
                legacy_sid = str(receipt["legacy_session_id"])
                if legacy_sid != sid:
                    raise AuthorityRefusal("invalid_params")
                existing_legacy = conn.execute(
                    "SELECT value FROM state_meta WHERE key = ?", (LEGACY_PREFIX + legacy_sid,),
                ).fetchone()
                if existing_legacy is not None and not _legacy_record_matches(
                    existing_legacy[0],
                    session_id=sid,
                    profile_id=str(receipt["profile_id"]),
                    principal_id=str(receipt["principal_id"]),
                    legacy_session_id=legacy_sid,
                ):
                    raise AuthorityRefusal("admission_conflict")
                conn.execute(
                    "INSERT INTO state_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                    (
                        LEGACY_PREFIX + legacy_sid,
                        _encode_json(
                            _legacy_record_payload(
                                session_id=sid,
                                profile_id=str(receipt["profile_id"]),
                                principal_id=str(receipt["principal_id"]),
                                legacy_session_id=legacy_sid,
                            )
                        ),
                    ),
                )
            policy, entry = receipt["policy"], receipt["entry"]
            started = datetime.fromisoformat(entry["created_at"]).timestamp()
            conn.execute(
                "INSERT INTO binding_targets(session_id, owner_id, source, route, started_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id) DO NOTHING",
                (sid, sid, policy["source"], route, started),
            )
            conn.execute(
                "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES ('', ?, ?, ?)",
                (route, _encode_json(entry), started),
            )
            conn.execute("INSERT INTO state_meta(key, value) VALUES (?, ?)", (key, encoded))
            return receipt, True

        self._check_aurora_session_ownership(str(sid))
        saved_receipt, created = self._local.write(_do, setup=ensure_binding_tables)
        saved_entry = saved_receipt.get("entry") or {}
        aurora_created = self._ensure_aurora_session(
            session_id=str(saved_receipt["session_id"]),
            receipt=saved_receipt,
            entry=saved_entry,
            created_source=binding.created_source,
        )
        return ReservedBinding(binding=binding_record(saved_receipt), created=created or aurora_created)

    def adopt_untracked_compression(self, *, epoch: int, session_id: SessionId, expected: SessionBinding) -> None:
        del session_id, expected
        self._local.write(lambda conn: self._local.check_epoch(conn, epoch, write=True), setup=ensure_binding_tables)

    def reset_target(self, *, epoch: int, parent_session_id: SessionId, entry: Mapping[str, JsonValue]) -> None:
        entry_dict = dict(entry)
        child_id = str(entry_dict.get("session_id") or "")
        if not child_id:
            raise AuthorityRefusal("invalid_params")

        def _do(conn: sqlite3.Connection) -> None:
            self._local.check_epoch(conn, epoch, write=True)
            parent = conn.execute(
                "SELECT owner_id, source, route, end_reason FROM binding_targets WHERE session_id = ?",
                (parent_session_id,),
            ).fetchone()
            if parent is None or parent["end_reason"] == "compression":
                raise AuthorityRefusal("admission_conflict")
            owner = str(parent["owner_id"])
            saved_row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (POLICY_PREFIX + owner,)).fetchone()
            if saved_row is None:
                raise AuthorityRefusal("storage_unavailable")
            try:
                receipt = json.loads(saved_row[0])
            except (ValueError, TypeError) as exc:
                raise AuthorityRefusal("storage_unavailable") from exc
            if receipt.get("entry", {}).get("session_id") != parent_session_id:
                raise AuthorityRefusal("admission_conflict")
            if table_exists(conn, "worker_executions"):
                for sid in sorted({owner, str(parent_session_id)}):
                    rows = conn.execute(
                        "SELECT status FROM worker_executions WHERE session_id = ? AND status != 'terminal'",
                        (sid,),
                    ).fetchall()
                    statuses = {str(r[0]) for r in rows}
                    if "unknown" in statuses:
                        raise AuthorityRefusal("unknown_execution")
                    if statuses:
                        raise AuthorityRefusal("session_busy")
            now = time.time()
            lineage = list(receipt.get("lineage") or [owner])
            if child_id not in lineage:
                lineage.append(child_id)
            updated = dict(receipt, entry=entry_dict, lineage=lineage)
            conn.execute(
                "UPDATE binding_targets SET ended_at = COALESCE(ended_at, ?), end_reason = 'session_reset' "
                "WHERE session_id = ?",
                (now, parent_session_id),
            )
            conn.execute(
                "INSERT INTO binding_targets(session_id, owner_id, source, route, parent_session_id, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET owner_id=excluded.owner_id, route=excluded.route",
                (child_id, owner, parent["source"], receipt["route"], parent_session_id, now),
            )
            conn.execute(
                "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES ('', ?, ?, ?) "
                "ON CONFLICT(scope, session_key) DO UPDATE SET entry_json=excluded.entry_json, updated_at=excluded.updated_at",
                (receipt["route"], _encode_json(entry_dict), now),
            )
            conn.execute(
                "UPDATE state_meta SET value = ? WHERE key = ?",
                (_encode_json(updated), POLICY_PREFIX + owner),
            )

        self._local.write(_do, setup=ensure_binding_tables)

    def end_idle(self, *, epoch: int, session_id: SessionId, target_id: SessionId, reason: str) -> int:
        def _do(conn: sqlite3.Connection) -> int:
            self._local.check_epoch(conn, epoch, write=True)
            if table_exists(conn, "worker_executions"):
                busy = conn.execute(
                    "SELECT 1 FROM worker_executions WHERE session_id IN (?, ?) "
                    "AND status IN ('registered', 'running', 'unknown') LIMIT 1",
                    (session_id, target_id),
                ).fetchone()
                if busy is not None:
                    return 0
            return int(
                conn.execute(
                    "UPDATE binding_targets SET ended_at = ?, end_reason = ? "
                    "WHERE session_id = ? AND ended_at IS NULL",
                    (time.time(), reason, target_id),
                ).rowcount
            )

        return self._local.write(_do, setup=ensure_binding_tables)

    def bind_api(
        self,
        *,
        epoch: int,
        binding: NewApiBinding,
        gate: AdmissionGate = None,
        walked_from: SessionId | None = None,
    ) -> None:
        receipt = dict(binding.receipt)

        def _do(conn: sqlite3.Connection) -> None:
            self._local.check_epoch(conn, epoch, write=True)
            raise_gate(gate)
            if conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (RETIRED_PREFIX + binding.session_id,)).fetchone():
                raise AuthorityRefusal("not_found")
            if walked_from and not keep_passed_fences(conn, partial(api_generation_id, walked_from), binding.session_id):
                raise AuthorityRefusal("chain_moved")
            saved = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", (API_BINDING_PREFIX + binding.session_id,),
            ).fetchone()
            if saved is not None:
                stored = json.loads(saved[0])
                if stored.get("storage_source", "api_server") != binding.storage_source:
                    raise AuthorityRefusal("permission_denied")
                if binding.declared_key and stored.get("declared_key") != binding.declared_key:
                    raise AuthorityRefusal("admission_conflict")
                return
            if binding.declared_key:
                existing_declared = conn.execute(
                    "SELECT value FROM state_meta WHERE key = ?", (API_DECLARED_PREFIX + binding.declared_key,),
                ).fetchone()
                if existing_declared and existing_declared[0] != binding.session_id:
                    raise AuthorityRefusal("admission_conflict")
                conn.execute(
                    "INSERT INTO state_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                    (API_DECLARED_PREFIX + binding.declared_key, binding.session_id),
                )
            row = conn.execute(
                "SELECT source, route, title FROM binding_targets WHERE session_id = ?", (binding.session_id,),
            ).fetchone()
            if row is not None and row["source"] != binding.storage_source:
                raise AuthorityRefusal("permission_denied")
            if binding.storage_source == "bot_room":
                if row is not None and row["title"] != binding.title:
                    raise AuthorityRefusal("admission_conflict")
                if (
                    binding.title
                    and conn.execute(
                        "SELECT 1 FROM binding_targets WHERE title = ? AND session_id != ?",
                        (binding.title, binding.session_id),
                    ).fetchone()
                ):
                    raise AuthorityRefusal("admission_conflict")
            existing = conn.execute(
                "SELECT entry_json FROM gateway_routing WHERE scope = '' AND session_key = ?", (binding.route,),
            ).fetchone()
            if existing is not None:
                held = json.loads(existing[0]).get("session_id")
                if held != binding.session_id:
                    if conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (API_BINDING_PREFIX + str(held),)).fetchone():
                        raise AuthorityRefusal("admission_conflict")
            conn.execute(
                "INSERT INTO binding_targets(session_id, owner_id, source, route, title, started_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET route=excluded.route, title=COALESCE(excluded.title, binding_targets.title)",
                (
                    binding.session_id, binding.session_id, binding.storage_source,
                    binding.route, binding.title, binding.started_at,
                ),
            )
            conn.execute(
                "INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES ('', ?, ?, ?) "
                "ON CONFLICT(scope, session_key) DO UPDATE SET entry_json=excluded.entry_json, updated_at=excluded.updated_at",
                (binding.route, _encode_json(dict(binding.entry)), binding.started_at),
            )
            conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                (API_BINDING_PREFIX + binding.session_id, _encode_json(receipt)),
            )

        self._local.write(_do, setup=ensure_binding_tables)

    def release_handed_off_receipts(self, *, epoch: int, lanes: frozenset[str]) -> dict[str, tuple[str, str]]:
        def _do(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
            self._local.check_epoch(conn, epoch, write=True)
            if not table_exists(conn, "routing_peers"):
                return {}
            handed: dict[str, tuple[str, str]] = {}
            for key, raw in conn.execute(
                "SELECT key, value FROM state_meta WHERE key GLOB ?", (POLICY_PREFIX + "*",),
            ).fetchall():
                try:
                    receipt = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(receipt, dict):
                    continue
                target = _policy_target(raw)
                if not target:
                    continue
                peer = conn.execute(
                    "SELECT session_key, source FROM routing_peers WHERE session_id = ?", (target,),
                ).fetchone()
                if peer is None:
                    continue
                if peer["session_key"] and peer["session_key"] != receipt.get("route") and peer["source"] in lanes:
                    owner = key[len(POLICY_PREFIX):]
                    conn.execute("DELETE FROM state_meta WHERE key = ?", (key,))
                    conn.execute("DELETE FROM state_meta WHERE key = ?", (LEGACY_PREFIX + owner,))
                    handed[owner] = (str(target), str(peer["source"]))
            return handed

        return self._local.write(_do, setup=ensure_binding_tables)

    def quarantine_receipt(self, *, epoch: int, session_id: SessionId, reason: str = "") -> bool:
        quarantined_prefix = "gateway.local_policy.quarantined.v1."
        key = POLICY_PREFIX + session_id

        def _do(conn: sqlite3.Connection) -> bool:
            self._local.check_epoch(conn, epoch, write=True)
            row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
            if row is None:
                return False
            payload = _encode_json({
                "quarantined_at": time.time(),
                "reason": str(reason or ""),
                "receipt": row["value"],
            })
            conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (quarantined_prefix + session_id, payload),
            )
            conn.execute(
                "DELETE FROM state_meta WHERE key IN (?, ?, ?)",
                (key, LEGACY_PREFIX + session_id, VIEWER_CLOSE_PREFIX + session_id),
            )
            return True

        return self._local.write(_do, setup=ensure_binding_tables)

    # ── reads ───────────────────────────────────────────────────────────────

    def target_has_history(self, session_id: str) -> bool:
        def _read(conn: sqlite3.Connection) -> bool:
            if table_exists(conn, "worker_executions"):
                if conn.execute(
                    "SELECT 1 FROM worker_executions WHERE session_id = ? LIMIT 1", (session_id,),
                ).fetchone():
                    return True
            if table_exists(conn, "binding_targets"):
                if conn.execute(
                    "SELECT 1 FROM binding_targets WHERE parent_session_id = ? LIMIT 1", (session_id,),
                ).fetchone():
                    return True
            return False

        return self._local.read(_read, default=False)

    def receipt(self, session_id: SessionId) -> SessionBinding:
        def _read(conn: sqlite3.Connection) -> Optional[str]:
            key = POLICY_PREFIX + session_id
            if table_exists(conn, "state_meta"):
                row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    return str(row[0])
            if table_exists(conn, "coordination"):
                row = conn.execute(
                    "SELECT value FROM coordination WHERE namespace = 'state_meta' AND key = ?", (key,),
                ).fetchone()
                if row is not None:
                    return _decode_coordination_meta_value(str(row[0]))
            return None

        raw = self._local.read(_read, default=None)
        if raw is None:
            raise AuthorityRefusal("storage_unavailable")
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("invalid receipt")
        except (TypeError, ValueError) as exc:
            raise AuthorityRefusal("storage_unavailable") from exc
        return binding_record(value)

    def local_session_ids(self) -> list[SessionId]:
        def _read(conn: sqlite3.Connection) -> list[SessionId]:
            seen: dict[str, None] = {}
            if table_exists(conn, "state_meta"):
                for (key,) in conn.execute(
                    "SELECT key FROM state_meta WHERE key GLOB ? ORDER BY rowid", (POLICY_PREFIX + "*",),
                ).fetchall():
                    seen[str(key)[len(POLICY_PREFIX):]] = None
            if table_exists(conn, "coordination"):
                for (key,) in conn.execute(
                    "SELECT key FROM coordination WHERE namespace = 'state_meta' AND key GLOB ? ORDER BY rowid",
                    (POLICY_PREFIX + "*",),
                ).fetchall():
                    seen.setdefault(str(key)[len(POLICY_PREFIX):], None)
            return [SessionId(sid) for sid in seen]

        return self._local.read(_read, default=[])

    def list_lineages(self) -> list[LocalLineage]:
        def _read(conn: sqlite3.Connection) -> list[LocalLineage]:
            raw_by_key: dict[str, str] = {}
            if table_exists(conn, "state_meta"):
                for key, raw in conn.execute(
                    "SELECT key, value FROM state_meta WHERE key GLOB ? ORDER BY rowid", (POLICY_PREFIX + "*",),
                ).fetchall():
                    raw_by_key[str(key)] = str(raw)
            if table_exists(conn, "coordination"):
                for key, raw in conn.execute(
                    "SELECT key, value FROM coordination WHERE namespace = 'state_meta' AND key GLOB ? ORDER BY rowid",
                    (POLICY_PREFIX + "*",),
                ).fetchall():
                    raw_by_key.setdefault(str(key), _decode_coordination_meta_value(str(raw)))
            found: list[LocalLineage] = []
            for raw in raw_by_key.values():
                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                owner = payload.get("session_id")
                lineage = payload.get("lineage")
                if not isinstance(owner, str) or not isinstance(lineage, list):
                    continue
                found.append(
                    LocalLineage(
                        owner=SessionId(owner),
                        lineage=tuple(SessionId(sid) for sid in lineage if isinstance(sid, str)),
                    )
                )
            return found

        return self._local.read(_read, default=[])

    def binding_marks(self, session_id: SessionId, *, lineage_of: SessionId | None = None) -> BindingMarks:
        def _read(conn: sqlite3.Connection) -> BindingMarks:
            policy = (
                conn.execute(
                    "SELECT 1 FROM state_meta WHERE key = ?", (POLICY_PREFIX + session_id,),
                ).fetchone()
                is not None
            )
            legacy = (
                conn.execute(
                    "SELECT 1 FROM state_meta WHERE key = ?", (LEGACY_PREFIX + session_id,),
                ).fetchone()
                is not None
            )
            owner = (
                SessionId(_lineage_owner_conn(conn, lineage_of))
                if lineage_of is not None and (policy or legacy)
                else None
            )
            return BindingMarks(policy=policy, legacy=legacy, lineage_owner=owner)

        return self._local.read(_read, default=BindingMarks(policy=False, legacy=False, lineage_owner=None))

    def lineage_owner(self, session_id: SessionId) -> SessionId:
        return self._local.read(
            lambda conn: SessionId(_lineage_owner_conn(conn, session_id)),
            default=SessionId(session_id),
        )

    def conversation_ids(self, session_id: SessionId) -> list[SessionId]:
        def _read(conn: sqlite3.Connection) -> list[SessionId]:
            owner = _lineage_owner_conn(conn, session_id)
            saved = conn.execute("SELECT value FROM state_meta WHERE key = ?", (POLICY_PREFIX + owner,)).fetchone()
            try:
                lineage = json.loads(saved[0]).get("lineage") if saved else None
            except (ValueError, TypeError, AttributeError):
                lineage = None
            if not isinstance(lineage, list):
                return [SessionId(session_id)]
            return [SessionId(sid) for sid in dict.fromkeys([owner, *(s for s in lineage if isinstance(s, str))])]

        return self._local.read(_read, default=[SessionId(session_id)])

    def validate_lineage(self, receipt: SessionBinding) -> SessionId:
        expected_id = local_session_id(receipt.profile_id, receipt.principal_id, receipt.request_id)
        if receipt.session_id != expected_id:
            if not receipt.legacy_session_id or receipt.legacy_session_id != receipt.session_id:
                raise AuthorityRefusal("storage_unavailable")
            legacy_owner = self._local.read(
                lambda conn: (
                    row[0]
                    if (
                        row := conn.execute(
                            "SELECT value FROM state_meta WHERE key = ?",
                            (LEGACY_PREFIX + receipt.legacy_session_id,),
                        ).fetchone()
                    )
                    is not None
                    else None
                ),
                default=None,
            )
            if not _legacy_record_matches(
                legacy_owner,
                session_id=receipt.session_id,
                profile_id=receipt.profile_id,
                principal_id=receipt.principal_id,
                legacy_session_id=receipt.legacy_session_id,
            ):
                raise AuthorityRefusal("storage_unavailable")
        lineage = receipt.lineage
        if not lineage or len(set(lineage)) != len(lineage):
            raise AuthorityRefusal("storage_unavailable")
        if lineage[0] != receipt.session_id or lineage[-1] != receipt.current_target:
            raise AuthorityRefusal("storage_unavailable")
        return receipt.current_target

    def compression_adoptable(self, receipt: SessionBinding) -> bool:
        del receipt
        self._local.ensure_open()
        return False

    def restorable(self, receipt: SessionBinding) -> SessionBinding:
        self.validate_lineage(receipt)
        return receipt

    def authorize_history(
        self,
        *,
        session_id: SessionId,
        profile_id: str,
        subject: str,
        may_create: bool,
        native_transport: bool | None = None,
        owner: OwnerRule | None,
    ) -> bool:
        del profile_id, may_create, native_transport

        def _read(conn: sqlite3.Connection) -> bool:
            saved = conn.execute("SELECT value FROM state_meta WHERE key = ?", (BINDING_PREFIX + session_id,)).fetchone()
            if saved is None:
                return False
            if not binding_names(saved[0], subject, owner):
                raise AuthorityRefusal("permission_denied")
            return True

        return self._local.read(_read, default=False)

    def api_binding(self, session_id: SessionId) -> ApiBinding | None:
        def _read(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
            saved = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", (API_BINDING_PREFIX + session_id,),
            ).fetchone()
            return json.loads(saved[0]) if saved else None

        receipt = self._local.read(_read, default=None)
        if receipt is None:
            return None
        identity = receipt.get("room_identity")
        return ApiBinding(
            profile_id=receipt["profile_id"],
            session_id=SessionId(receipt["session_id"]),
            route=receipt["route"],
            entry=receipt["entry"],
            declared_key=receipt.get("declared_key"),
            storage_source=receipt.get("storage_source", "api_server"),
            room_identity=tuple(identity) if identity is not None else None,
            room_generation=int(receipt.get("room_generation", 0)),
        )

    def declared_session(self, declared_key: str) -> SessionId | None:
        def _read(conn: sqlite3.Connection) -> Optional[SessionId]:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", (API_DECLARED_PREFIX + declared_key,),
            ).fetchone()
            return SessionId(str(row[0])) if row is not None else None

        return self._local.read(_read, default=None)

    def legacy_adoption_scan(self, owner: OwnerRule) -> LegacyAdoptionScan:
        del owner

        def _read(conn: sqlite3.Connection) -> frozenset[str]:
            bound = {
                str(row[0])
                for row in conn.execute(
                    "SELECT key FROM state_meta WHERE key LIKE ? OR key LIKE ?",
                    (POLICY_PREFIX + "%", LEGACY_PREFIX + "%"),
                ).fetchall()
            }
            return frozenset(
                key[len(prefix):]
                for key in bound
                for prefix in (POLICY_PREFIX, LEGACY_PREFIX)
                if key.startswith(prefix)
            )

        return LegacyAdoptionScan(session_ids=(), marked=self._local.read(_read, default=frozenset()))

    def history_binding(self, session_id: SessionId) -> Optional[str]:
        def _read(conn: sqlite3.Connection) -> Optional[str]:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", (BINDING_PREFIX + session_id,),
            ).fetchone()
            return None if row is None else str(row[0])

        return self._local.read(_read, default=None)

    def handoff_head(self, session_id: SessionId) -> tuple[Optional[SessionId], SessionId]:
        def _read(conn: sqlite3.Connection) -> tuple[Optional[SessionId], SessionId]:
            owner = _lineage_owner_conn(conn, session_id)
            saved = conn.execute("SELECT value FROM state_meta WHERE key = ?", (POLICY_PREFIX + owner,)).fetchone()
            target = _policy_target(saved[0]) if saved else None
            if target:
                return SessionId(owner), SessionId(target)
            return None, SessionId(session_id)

        return self._local.read(_read, default=(None, SessionId(session_id)))

    def boot_session_ids(self) -> list[SessionId]:
        def _read(conn: sqlite3.Connection) -> list[SessionId]:
            has_targets = table_exists(conn, "binding_targets")
            ids: list[SessionId] = []
            for key, raw in conn.execute(
                "SELECT key, value FROM state_meta WHERE key GLOB ?", (POLICY_PREFIX + "*",),
            ).fetchall():
                owner = str(key)[len(POLICY_PREFIX):]
                target = _policy_target(raw)
                if target is None:
                    ids.append(SessionId(owner))
                    continue
                if conn.execute("SELECT 1 FROM state_meta WHERE key = ?", (VIEWER_CLOSE_PREFIX + owner,)).fetchone():
                    ids.append(SessionId(owner))
                    continue
                if not has_targets:
                    ids.append(SessionId(owner))
                    continue
                row = conn.execute(
                    "SELECT ended_at, end_reason FROM binding_targets WHERE session_id = ?", (target,),
                ).fetchone()
                if row is None or row["ended_at"] is None or row["end_reason"] == "compression":
                    ids.append(SessionId(owner))
            return ids

        return self._local.read(_read, default=[])
