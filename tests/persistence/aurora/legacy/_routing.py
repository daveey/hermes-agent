"""Host-local ``RoutingRepository`` on ``aurora-coordination.db``.

Stores the gateway routing index (``gateway_routing``), route retirement fences (``state_meta``),
host-local peer routing metadata (``routing_peers``), and Telegram DM topic mode/bindings
(``telegram_dm_topic_mode``, ``telegram_dm_topic_bindings`` — with NO ``REFERENCES sessions(id)``
foreign keys and NO ``sessions`` table).
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence.conversation.sessions import RECOVERABLE_END_REASONS
from persistence.core.artifacts import SessionArtifacts
from persistence.core.identity import JsonValue, SessionId
from persistence.gateway.routing import PEER_RESET_END_REASONS, TOPIC_SCHEMA_META_KEY, NeverActivePrune, NeverActiveSession, OrphanReport, RecoveredPeerSession, TopicAlreadyLinked, TopicBinding, normalize_topic_profile_name, route_namespace
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX
from tests._fixtures.persistence_sqlite.conversation._store.retirement import _mark_retired, entry_session_id
from persistence.gateway.route_fences import ROUTE_FENCE_PREFIX, route_fence_key
from tests._fixtures.persistence_sqlite.gateway._routes import _reclaim_expired
from persistence.aurora._codec import session_record
from persistence.aurora.coordination_cp import routing_shadows
from tests.persistence.aurora.legacy._local import LocalCoordination, ensure_routing_table, ensure_state_meta_table, table_exists

__all__ = ["AuroraRouting", "ensure_routing_peers_table"]

# FK-free route retirement predicate (no local ``sessions`` table).
_ROUTE_RETIRED_SQL = """(
    EXISTS (SELECT 1 FROM state_meta m
             WHERE m.key = :retired_prefix || json_extract(:entry, '$.session_id')
               AND (:ns = 'main' OR NOT CASE WHEN json_valid(m.value)
                                             THEN json_extract(m.value, '$.own') IS NOT NULL ELSE 0 END))
    OR EXISTS (SELECT 1 FROM state_meta f
                WHERE f.key = :fence_prefix || :ns || ':' || json_extract(:entry, '$.session_id')
                  AND NOT CASE WHEN json_valid(f.value)
                               THEN coalesce(json_extract(f.value, '$.expires')
                                             AND json_extract(f.value, '$.retired_at') < :now - :horizon, 0)
                               ELSE 0 END))"""


def _route_retired_params(session_key: str, entry_json: str, now: float) -> dict[str, Any]:
    return {
        "entry": entry_json,
        "ns": route_namespace(session_key),
        "now": now,
        "horizon": RETRY_HORIZON_S,
        "retired_prefix": RETIRED_PREFIX,
        "fence_prefix": ROUTE_FENCE_PREFIX,
    }


def ensure_routing_peers_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS routing_peers ("
        "session_id TEXT PRIMARY KEY, "
        "source TEXT NOT NULL, "
        "created_source TEXT, "
        "user_id TEXT, "
        "session_key TEXT, "
        "chat_id TEXT, "
        "chat_type TEXT, "
        "thread_id TEXT, "
        "display_name TEXT, "
        "origin_json TEXT, "
        "profile_name TEXT, "
        "transport_profile TEXT, "
        "started_at REAL NOT NULL, "
        "last_activity_at REAL, "
        "ended_at REAL, "
        "end_reason TEXT)"
    )


def _ensure_routing_schema(conn: sqlite3.Connection) -> None:
    ensure_state_meta_table(conn)
    ensure_routing_table(conn)


def _ensure_topic_schema(conn: sqlite3.Connection) -> None:
    ensure_state_meta_table(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS coordination ("
        "namespace TEXT, key TEXT, value TEXT NOT NULL, PRIMARY KEY(namespace,key))"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS telegram_dm_topic_mode (
            profile_name TEXT NOT NULL DEFAULT 'default',
            chat_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            activated_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            has_topics_enabled INTEGER,
            allows_users_to_create_topics INTEGER,
            capability_checked_at REAL,
            intro_message_id TEXT,
            pinned_message_id TEXT,
            PRIMARY KEY (profile_name, chat_id)
        )"""
    )
    # Strictly NO REFERENCES sessions(id) foreign key!
    conn.execute(
        """CREATE TABLE IF NOT EXISTS telegram_dm_topic_bindings (
            profile_name TEXT NOT NULL DEFAULT 'default',
            chat_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            session_key TEXT NOT NULL,
            session_id TEXT NOT NULL,
            managed_mode TEXT NOT NULL DEFAULT 'auto',
            linked_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (profile_name, chat_id, thread_id)
        )"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_session "
        "ON telegram_dm_topic_bindings(session_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_user "
        "ON telegram_dm_topic_bindings(profile_name, user_id, chat_id)"
    )
    conn.execute(
        "INSERT INTO state_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (TOPIC_SCHEMA_META_KEY, "3"),
    )
    conn.execute(
        "INSERT INTO coordination (namespace, key, value) VALUES ('state_meta', ?, ?) "
        "ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value",
        (TOPIC_SCHEMA_META_KEY, json.dumps("3")),
    )


def _topic_binding_from_row(row: sqlite3.Row) -> TopicBinding:
    known = TopicBinding.__dataclass_fields__
    return TopicBinding(**{key: value for key, value in dict(row).items() if key in known})


def _peer_to_recovered(row: sqlite3.Row) -> RecoveredPeerSession:
    origin: Any = None
    if row["origin_json"]:
        try:
            parsed = json.loads(row["origin_json"])
            if isinstance(parsed, dict):
                origin = parsed
        except (ValueError, TypeError):
            origin = None
    wire: dict[str, Any] = {
        "id": row["session_id"],
        "source": row["source"],
        "created_source": row["created_source"],
        "profile_name": row["profile_name"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "end_reason": row["end_reason"],
        "last_activity_at": row["last_activity_at"],
        "metadata": {
            "user_id": row["user_id"],
            "session_key": row["session_key"],
            "chat_id": row["chat_id"],
            "chat_type": row["chat_type"],
            "thread_id": row["thread_id"],
            "display_name": row["display_name"],
            "origin": origin,
            "transport_profile": row["transport_profile"],
        },
    }
    return RecoveredPeerSession(session=session_record(wire), has_messages=False)


class AuroraRouting:
    """Gateway routing index, routing peers and Telegram DM topic state on ``aurora-coordination.db``."""

    def __init__(self, local: LocalCoordination) -> None:
        self._local = local

    # ── writes ──────────────────────────────────────────────────────────────

    def upsert_routing_entry(self, session_key: str, entry_json: str, *, routing_scope: str = "") -> None:
        if not session_key or not entry_json:
            return
        params = {"scope": routing_scope, "key": session_key, **_route_retired_params(session_key, entry_json, time.time())}

        def _do(conn: sqlite3.Connection) -> None:
            if routing_shadows.exact_noop(conn, self._local.home, session_key, entry_json, routing_scope):
                return
            conn.execute(
                f"""INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at)
                   SELECT :scope, :key, :entry, :now WHERE NOT {_ROUTE_RETIRED_SQL}
                   ON CONFLICT(scope, session_key) DO UPDATE SET
                       entry_json = excluded.entry_json,
                       updated_at = excluded.updated_at""",
                params,
            )

        self._local.write(_do, setup=_ensure_routing_schema)

    def replace_routing_entries(self, entries: Mapping[str, str], *, routing_scope: str = "") -> set[str]:
        now = time.time()
        rows = [
            {"scope": routing_scope, "key": k, **_route_retired_params(k, v, now)}
            for k, v in entries.items()
            if k and v
        ]

        def _do(conn: sqlite3.Connection) -> set[str]:
            preserved = routing_shadows.preserved_keys(conn, self._local.home, entries, routing_scope)
            if preserved:
                placeholders = ','.join('?' for _ in preserved)
                conn.execute(f"DELETE FROM gateway_routing WHERE scope = ? AND session_key NOT IN ({placeholders})",
                             (routing_scope, *sorted(preserved)))
            else:
                conn.execute("DELETE FROM gateway_routing WHERE scope = ?", (routing_scope,))
            writable = [row for row in rows if row['key'] not in preserved]
            if writable:
                conn.executemany(
                    "INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) "
                    "SELECT :scope, :key, :entry, :now WHERE NOT " + _ROUTE_RETIRED_SQL,
                    writable,
                )
            kept = {
                str(r[0]) for r in conn.execute(
                    "SELECT session_key FROM gateway_routing WHERE scope = ?", (routing_scope,),
                )
            }
            return {row["key"] for row in rows} - kept

        return self._local.write(_do, setup=_ensure_routing_schema)

    def fence_retired_routes(self, session_ids: Iterable[str], *, namespace: str, expiring: Iterable[str] = ()) -> None:
        ids = sorted({str(sid) for sid in session_ids if sid})
        if not ids:
            return
        expiring_set = set(expiring)

        def _do(conn: sqlite3.Connection) -> None:
            _reclaim_expired(conn, ROUTE_FENCE_PREFIX, time.time() - RETRY_HORIZON_S)
            owned: dict[str, set[str]] = {}
            for sid in ids:
                names = {namespace, "main"}
                for name in names:
                    _mark_retired(conn, route_fence_key(name, sid), expires=sid in expiring_set)
                owned[sid] = names
            for row in conn.execute("SELECT scope, session_key, entry_json FROM gateway_routing").fetchall():
                if route_namespace(row["session_key"]) in owned.get(entry_session_id(row["entry_json"]) or "", set()):
                    conn.execute(
                        "DELETE FROM gateway_routing WHERE scope=? AND session_key=?",
                        (row["scope"], row["session_key"]),
                    )

        self._local.write(_do, setup=_ensure_routing_schema)

    def record_session_peer(
        self,
        session_id: str,
        *,
        source: str,
        user_id: str | None = None,
        session_key: str | None = None,
        chat_id: str | None = None,
        chat_type: str | None = None,
        thread_id: str | None = None,
        display_name: str | None = None,
        origin_json: str | None = None,
        include_compression_ancestors: bool = False,
        messaging_lane: bool = False,
        transport_profile: str | None = None,
    ) -> None:
        if not session_id or not session_key:
            return
        now = time.time()

        def _do(conn: sqlite3.Connection) -> None:
            ensure_routing_peers_table(conn)
            updated = conn.execute(
                """UPDATE routing_peers
                   SET session_key = ?, source = ?, user_id = ?, chat_id = ?,
                       chat_type = ?, thread_id = ?,
                       display_name = COALESCE(?, display_name),
                       origin_json = COALESCE(?, origin_json),
                       transport_profile = COALESCE(?, transport_profile),
                       last_activity_at = ?
                   WHERE session_id = ?""",
                (
                    session_key, source, user_id, chat_id, chat_type, thread_id,
                    display_name, origin_json, transport_profile, now, session_id,
                ),
            ).rowcount
            if not updated and not include_compression_ancestors:
                conn.execute(
                    """INSERT INTO routing_peers (
                           session_id, source, created_source, user_id, session_key, chat_id,
                           chat_type, thread_id, display_name, origin_json,
                           profile_name, transport_profile, started_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                    (
                        session_id, source, source, user_id, session_key, chat_id,
                        chat_type, thread_id, display_name, origin_json, transport_profile, now,
                    ),
                )
            if include_compression_ancestors and messaging_lane and table_exists(conn, "state_meta"):
                # Release any local creation receipt whose current target was moved onto a messaging lane.
                from persistence.authority.metadata_keys import LEGACY_PREFIX

                for key, raw in conn.execute(
                    "SELECT key, value FROM state_meta WHERE key GLOB ?", (POLICY_PREFIX + "*",),
                ).fetchall():
                    try:
                        receipt = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(receipt, dict):
                        continue
                    entry = receipt.get("entry")
                    if isinstance(entry, dict) and entry.get("session_id") == session_id and receipt.get("route") != session_key:
                        owner = key[len(POLICY_PREFIX):]
                        conn.execute("DELETE FROM state_meta WHERE key = ?", (key,))
                        conn.execute("DELETE FROM state_meta WHERE key = ?", (LEGACY_PREFIX + owner,))

        self._local.write(_do)

    def adopt_orphan(self, orphan_id: str, donor_id: str) -> bool:
        if not orphan_id or not donor_id or orphan_id == donor_id:
            return False
        self._local.ensure_writable()
        return False

    def prune_never_active(
        self, *, older_than_days: float, artifacts: SessionArtifacts | None = None, media_root: str,
    ) -> NeverActivePrune:
        del artifacts, media_root
        if older_than_days < 0:
            raise ValueError(f"older_than_days must be >= 0, got {older_than_days!r}")
        self._local.ensure_writable()
        return NeverActivePrune(0, 0, 0, (), ())

    def sweep_routing_entries_for_sessions(self, session_ids: Iterable[str]) -> int:
        targets = {str(sid) for sid in session_ids if sid}
        if not targets:
            return 0
        self._local.ensure_writable()
        if not self._local.path.exists():
            return 0

        def _do(conn: sqlite3.Connection) -> int:
            if not table_exists(conn, "gateway_routing"):
                return 0
            doomed: list[tuple[str, str]] = []
            for row in conn.execute("SELECT scope, session_key, entry_json FROM gateway_routing").fetchall():
                try:
                    entry = json.loads(row["entry_json"] or "{}")
                except (ValueError, TypeError, RecursionError):
                    continue
                if isinstance(entry, dict) and entry.get("session_id") in targets:
                    doomed.append((str(row["scope"]), str(row["session_key"])))
            if not doomed:
                return 0
            conn.executemany("DELETE FROM gateway_routing WHERE scope = ? AND session_key = ?", doomed)
            return len(doomed)

        return self._local.write(_do)

    def prepare_topic_storage(self) -> None:
        self._local.write(lambda conn: _ensure_topic_schema(conn))

    def enable_topic_mode(
        self,
        *,
        chat_id: str,
        user_id: str,
        profile_name: str = "default",
        has_topics_enabled: bool | None = None,
        allows_users_to_create_topics: bool | None = None,
    ) -> None:
        now = time.time()
        profile = normalize_topic_profile_name(profile_name)

        def _to_int(value: Optional[bool]) -> Optional[int]:
            return None if value is None else (1 if value else 0)

        def _do(conn: sqlite3.Connection) -> None:
            conn.execute(
                """INSERT INTO telegram_dm_topic_mode (
                    profile_name, chat_id, user_id, enabled, activated_at, updated_at,
                    has_topics_enabled, allows_users_to_create_topics,
                    capability_checked_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_name, chat_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    enabled = 1,
                    updated_at = excluded.updated_at,
                    has_topics_enabled = excluded.has_topics_enabled,
                    allows_users_to_create_topics = excluded.allows_users_to_create_topics,
                    capability_checked_at = excluded.capability_checked_at""",
                (
                    profile, str(chat_id), str(user_id), now, now,
                    _to_int(has_topics_enabled), _to_int(allows_users_to_create_topics), now,
                ),
            )

        self._local.write(_do, setup=_ensure_topic_schema)

    def disable_topic_mode(self, *, chat_id: str, profile_name: str = "default", clear_bindings: bool = True) -> None:
        self._local.ensure_writable()
        if not self._local.path.exists():
            return
        profile = normalize_topic_profile_name(profile_name)

        def _do(conn: sqlite3.Connection) -> None:
            if table_exists(conn, "telegram_dm_topic_mode"):
                conn.execute(
                    "UPDATE telegram_dm_topic_mode SET enabled = 0, updated_at = ? "
                    "WHERE profile_name = ? AND chat_id = ?",
                    (time.time(), profile, str(chat_id)),
                )
            if clear_bindings and table_exists(conn, "telegram_dm_topic_bindings"):
                conn.execute(
                    "DELETE FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ?",
                    (profile, str(chat_id)),
                )

        self._local.write(_do)

    def delete_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = "default") -> int:
        self._local.ensure_writable()
        if not self._local.path.exists():
            return 0
        chat_id_s, thread_id_s = str(chat_id), str(thread_id)
        profile = normalize_topic_profile_name(profile_name)

        def _do(conn: sqlite3.Connection) -> int:
            if not table_exists(conn, "telegram_dm_topic_bindings"):
                return 0
            deleted = conn.execute(
                "DELETE FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ? AND thread_id = ?",
                (profile, chat_id_s, thread_id_s),
            ).rowcount or 0
            if not deleted:
                return 0
            if table_exists(conn, "telegram_dm_topic_mode"):
                remaining = conn.execute(
                    "SELECT 1 FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ? LIMIT 1",
                    (profile, chat_id_s),
                ).fetchone()
                if remaining is None:
                    conn.execute(
                        "UPDATE telegram_dm_topic_mode SET enabled = 0, updated_at = ? "
                        "WHERE profile_name = ? AND chat_id = ?",
                        (time.time(), profile, chat_id_s),
                    )
            return int(deleted)

        return self._local.write(_do)

    def bind_topic(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_id: str,
        session_key: str,
        session_id: str,
        managed_mode: str = "auto",
        profile_name: str = "default",
        expected_session_id: str | None = None,
        move_session: bool = False,
    ) -> bool:
        now = time.time()
        chat_id_s, thread_id_s, user_id_s = str(chat_id), str(thread_id), str(user_id)
        session_key_s, session_id_s = str(session_key), str(session_id)
        profile = normalize_topic_profile_name(profile_name)

        def _do(conn: sqlite3.Connection) -> bool:
            if expected_session_id is not None:
                current = conn.execute(
                    "SELECT session_id FROM telegram_dm_topic_bindings "
                    "WHERE profile_name = ? AND chat_id = ? AND thread_id = ?",
                    (profile, chat_id_s, thread_id_s),
                ).fetchone()
                if current is None or str(current[0]) != str(expected_session_id):
                    return False
            existing = conn.execute(
                "SELECT profile_name, chat_id, thread_id FROM telegram_dm_topic_bindings WHERE session_id = ?",
                (session_id_s,),
            ).fetchone()
            if existing is not None:
                linked = (str(existing[0]), str(existing[1]), str(existing[2]))
                if linked != (profile, chat_id_s, thread_id_s):
                    if not move_session or linked[0] != profile:
                        raise TopicAlreadyLinked(session_id_s)
                    conn.execute("DELETE FROM telegram_dm_topic_bindings WHERE session_id = ?", (session_id_s,))
            conn.execute(
                """INSERT INTO telegram_dm_topic_bindings (
                    profile_name, chat_id, thread_id, user_id, session_key, session_id,
                    managed_mode, linked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_name, chat_id, thread_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    session_key = excluded.session_key,
                    session_id = excluded.session_id,
                    managed_mode = excluded.managed_mode,
                    updated_at = excluded.updated_at""",
                (profile, chat_id_s, thread_id_s, user_id_s, session_key_s, session_id_s, managed_mode, now, now),
            )
            return True

        return self._local.write(_do, setup=_ensure_topic_schema)

    # ── reads ───────────────────────────────────────────────────────────────

    def route_retired(self, session_key: str, entry_json: str) -> bool:
        params = _route_retired_params(session_key, entry_json, time.time())

        def _read(conn: sqlite3.Connection) -> bool:
            if not table_exists(conn, "state_meta"):
                return False
            row = conn.execute("SELECT " + _ROUTE_RETIRED_SQL, params).fetchone()
            return True if row is None else bool(row[0])

        return self._local.read(_read, default=False)

    def load_routing_entries(self, *, routing_scope: str = "") -> dict[str, str]:
        def _read(conn: sqlite3.Connection) -> dict[str, str]:
            rows = conn.execute(
                "SELECT session_key, entry_json FROM gateway_routing WHERE scope = ?", (routing_scope,),
            ).fetchall()
            return {str(r["session_key"]): str(r["entry_json"]) for r in rows}

        return self._local.read(_read, default={})

    def routing_entry_for_session(self, session_id: str) -> Mapping[str, JsonValue] | None:
        def _read(conn: sqlite3.Connection) -> Mapping[str, JsonValue] | None:
            for row in conn.execute("SELECT entry_json FROM gateway_routing").fetchall():
                try:
                    entry = json.loads(row["entry_json"] or "{}")
                except (ValueError, TypeError, RecursionError):
                    continue
                if isinstance(entry, dict) and entry.get("session_id") == session_id:
                    return entry
            return None

        return self._local.read(_read, default=None)

    def latest_session_for_peer(
        self,
        *,
        source: str,
        user_id: str | None = None,
        session_key: str | None = None,
        chat_id: str | None = None,
        chat_type: str | None = None,
        thread_id: str | None = None,
    ) -> RecoveredPeerSession | None:
        if not session_key:
            return None
        rec_sql = ", ".join(f"'{r}'" for r in sorted(RECOVERABLE_END_REASONS))
        reset_sql = ", ".join(f"'{r}'" for r in sorted(PEER_RESET_END_REASONS))

        def _read(conn: sqlite3.Connection) -> RecoveredPeerSession | None:
            row = conn.execute(
                f"""SELECT p.* FROM routing_peers p
                    WHERE p.session_key = ? AND p.source = ?
                      AND (p.ended_at IS NULL OR p.end_reason IN ({rec_sql}))
                      AND NOT EXISTS (
                          SELECT 1 FROM routing_peers b
                          WHERE b.session_key = p.session_key AND b.source = p.source
                            AND b.ended_at IS NOT NULL
                            AND b.end_reason IN ({reset_sql})
                            AND b.ended_at > COALESCE(p.last_activity_at, p.started_at)
                      )
                    ORDER BY COALESCE(p.last_activity_at, p.started_at) DESC
                    LIMIT 1""",
                (session_key, source),
            ).fetchone()
            if row is not None:
                return _peer_to_recovered(row)
            if chat_id is None or chat_type is None:
                return None
            row = conn.execute(
                f"""SELECT p.* FROM routing_peers p
                    WHERE p.source = ?
                      AND COALESCE(p.user_id, '') = COALESCE(?, '')
                      AND COALESCE(p.chat_id, '') = COALESCE(?, '')
                      AND COALESCE(p.chat_type, '') = COALESCE(?, '')
                      AND COALESCE(p.thread_id, '') = COALESCE(?, '')
                      AND (p.ended_at IS NULL OR p.end_reason IN ({rec_sql}))
                      AND NOT EXISTS (
                          SELECT 1 FROM routing_peers b
                          WHERE b.source = p.source
                            AND COALESCE(b.user_id, '') = COALESCE(p.user_id, '')
                            AND COALESCE(b.chat_id, '') = COALESCE(p.chat_id, '')
                            AND COALESCE(b.chat_type, '') = COALESCE(p.chat_type, '')
                            AND COALESCE(b.thread_id, '') = COALESCE(p.thread_id, '')
                            AND b.ended_at IS NOT NULL
                            AND b.end_reason IN ({reset_sql})
                            AND b.ended_at > COALESCE(p.last_activity_at, p.started_at)
                      )
                    ORDER BY COALESCE(p.last_activity_at, p.started_at) DESC
                    LIMIT 1""",
                (source, user_id, chat_id, chat_type, thread_id),
            ).fetchone()
            return _peer_to_recovered(row) if row is not None else None

        return self._local.read(_read, default=None)

    def session_for_origin(
        self,
        *,
        platform: str,
        chat_id: str,
        thread_id: str | None = None,
        user_id: str | None = None,
    ) -> str | None:
        if not platform or chat_id in (None, ""):
            return None
        query = (
            "SELECT session_id, user_id, started_at FROM routing_peers "
            "WHERE LOWER(source) = LOWER(?) AND session_key IS NOT NULL "
            "AND chat_id = ? AND ended_at IS NULL"
        )
        params: list[Any] = [platform, str(chat_id)]
        if thread_id is not None:
            query += " AND COALESCE(thread_id, '') = ?"
            params.append(str(thread_id))

        def _read(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            return [dict(r) for r in conn.execute(query + " ORDER BY started_at DESC", params).fetchall()]

        rows = self._local.read(_read, default=[])
        if not rows:
            return None
        if user_id:
            exact = [r for r in rows if str(r.get("user_id") or "") == str(user_id)]
            if exact:
                return str(exact[0]["session_id"])
            if len(rows) > 1:
                return None
        elif len({u for u in (str(r.get("user_id") or "").strip() for r in rows) if u}) > 1:
            return None
        return str(rows[0]["session_id"])

    def orphaned_sessions(self, *, max_gap_s: float | None = None) -> tuple[OrphanReport, ...]:
        del max_gap_s
        self._local.ensure_open()
        return ()

    def never_active_keyed_sessions(self, *, older_than_days: float) -> tuple[NeverActiveSession, ...]:
        if older_than_days < 0:
            raise ValueError(f"older_than_days must be >= 0, got {older_than_days!r}")
        self._local.ensure_open()
        return ()

    def is_topic_mode_enabled(self, *, chat_id: str, user_id: str, profile_name: str = "default") -> bool:
        profile = normalize_topic_profile_name(profile_name)

        def _read(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT enabled FROM telegram_dm_topic_mode WHERE profile_name = ? AND chat_id = ? AND user_id = ?",
                (profile, str(chat_id), str(user_id)),
            ).fetchone()
            return bool(row[0]) if row is not None else False

        return self._local.read(_read, default=False)

    def get_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = "default") -> TopicBinding | None:
        profile = normalize_topic_profile_name(profile_name)

        def _read(conn: sqlite3.Connection) -> TopicBinding | None:
            row = conn.execute(
                "SELECT * FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ? AND thread_id = ?",
                (profile, str(chat_id), str(thread_id)),
            ).fetchone()
            return _topic_binding_from_row(row) if row is not None else None

        return self._local.read(_read, default=None)

    def list_topic_bindings_for_chat(self, *, chat_id: str, profile_name: str = "default") -> tuple[TopicBinding, ...]:
        profile = normalize_topic_profile_name(profile_name)

        def _read(conn: sqlite3.Connection) -> tuple[TopicBinding, ...]:
            rows = conn.execute(
                "SELECT * FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ? "
                "ORDER BY updated_at DESC",
                (profile, str(chat_id)),
            ).fetchall()
            return tuple(_topic_binding_from_row(row) for row in rows)

        return self._local.read(_read, default=())

    def get_topic_binding_for_session(self, *, session_id: str) -> TopicBinding | None:
        def _read(conn: sqlite3.Connection) -> TopicBinding | None:
            row = conn.execute(
                "SELECT * FROM telegram_dm_topic_bindings WHERE session_id = ?", (str(session_id),),
            ).fetchone()
            return _topic_binding_from_row(row) if row is not None else None

        return self._local.read(_read, default=None)

    def is_session_linked_to_topic(self, *, session_id: str) -> bool:
        def _read(conn: sqlite3.Connection) -> bool:
            return (
                conn.execute(
                    "SELECT 1 FROM telegram_dm_topic_bindings WHERE session_id = ? LIMIT 1", (str(session_id),),
                ).fetchone()
                is not None
            )

        return self._local.read(_read, default=False)
