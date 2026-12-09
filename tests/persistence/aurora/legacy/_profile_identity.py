"""Host-local ``ProfileIdentityRepository`` on ``aurora-coordination.db``.

Rewrites or purges profile identity across whichever host-local coordination tables exist
(``gateway_routing``, ``gateway_heartbeats``, ``delivery_obligations``, ``telegram_dm_topic_*``,
``routing_peers`` and ``state_meta`` receipts). Absent tables are skipped (their counts remain
``None``) and no ``sessions`` table is ever queried or created.
"""
from __future__ import annotations

import json
import sqlite3
import time

from persistence.housekeeping.profile_identity import ProfileIdentityCollision, ProfilePurgeCounts, ProfileRekeyCounts
from persistence.authority.metadata_keys import API_BINDING_PREFIX, POLICY_PREFIX
from tests._fixtures.persistence_sqlite.housekeeping.profile_identity import _moved_key, _optional_table_columns, _rekey_entry, _rekey_session_receipts
from tests.persistence.aurora.legacy._local import LocalCoordination

__all__ = ["AuroraProfileIdentity"]


def _check_rekey_collisions(
    conn: sqlite3.Connection,
    existing: set[str],
    opt_columns: dict[str, set[str]],
    old: str,
    new: str,
    old_ns: str,
    new_ns: str,
) -> None:
    ns_len = len(old_ns)
    if "gateway_routing" in existing:
        collision = conn.execute(
            "SELECT old.scope, ? || substr(old.session_key, ?) "
            "FROM gateway_routing AS old JOIN gateway_routing AS target "
            "ON target.scope = old.scope "
            "AND target.session_key = ? || substr(old.session_key, ?) "
            "WHERE substr(old.session_key, 1, ?) = ? LIMIT 1",
            (new_ns, ns_len + 1, new_ns, ns_len + 1, ns_len, old_ns),
        ).fetchone()
        if collision is not None:
            raise ProfileIdentityCollision(
                new, f"profile routing collision in scope {collision[0]!r}: {collision[1]!r}",
            )
    for table, columns in (
        ("telegram_dm_topic_mode", ("chat_id",)),
        ("telegram_dm_topic_bindings", ("chat_id", "thread_id")),
    ):
        if "profile_name" not in opt_columns.get(table, set()):
            continue
        equality = " AND ".join(f"target.{col} = old.{col}" for col in columns)
        collision = conn.execute(
            f"SELECT 1 FROM {table} AS old JOIN {table} AS target "
            f"ON target.profile_name = ? AND {equality} "
            "WHERE old.profile_name = ? LIMIT 1",
            (new, old),
        ).fetchone()
        if collision is not None:
            raise ProfileIdentityCollision(new, f"profile identity collision in {table}")


def _rekey_scalar_tables(
    conn: sqlite3.Connection,
    existing: set[str],
    opt_columns: dict[str, set[str]],
    old: str,
    new: str,
    old_ns: str,
    new_ns: str,
    counts: dict[str, int],
) -> None:
    ns_len = len(old_ns)
    if "gateway_heartbeats" in existing:
        counts["gateway_heartbeats_profile"] = conn.execute(
            "UPDATE gateway_heartbeats SET profile = ? WHERE profile = ?", (new, old),
        ).rowcount

    if "delivery_obligations" in existing:
        if "adapter_profile" in opt_columns.get("delivery_obligations", set()):
            counts["delivery_obligations_adapter_profile"] = conn.execute(
                "UPDATE delivery_obligations SET adapter_profile = ? WHERE adapter_profile = ?",
                (new, old),
            ).rowcount
        counts["delivery_obligations_session_key"] = conn.execute(
            "UPDATE delivery_obligations SET session_key = ? || substr(session_key, ?) "
            "WHERE substr(session_key, 1, ?) = ?",
            (new_ns, ns_len + 1, ns_len, old_ns),
        ).rowcount

    for table in ("telegram_dm_topic_mode", "telegram_dm_topic_bindings"):
        if "profile_name" in opt_columns.get(table, set()):
            counts[f"{table}_profile_name"] = conn.execute(
                f"UPDATE {table} SET profile_name = ? WHERE profile_name = ?",
                (new, old),
            ).rowcount
    if "session_key" in opt_columns.get("telegram_dm_topic_bindings", set()):
        counts["telegram_dm_topic_bindings_session_key"] = conn.execute(
            "UPDATE telegram_dm_topic_bindings "
            "SET session_key = ? || substr(session_key, ?) "
            "WHERE substr(session_key, 1, ?) = ?",
            (new_ns, ns_len + 1, ns_len, old_ns),
        ).rowcount


def _rekey_gateway_routing(
    conn: sqlite3.Connection,
    old: str,
    new: str,
    old_ns: str,
    new_ns: str,
) -> int:
    ns_len = len(old_ns)
    routing = conn.execute(
        "SELECT rowid, session_key, entry_json FROM gateway_routing "
        "WHERE substr(session_key, 1, ?) = ?",
        (ns_len, old_ns),
    ).fetchall()
    for rowid, session_key, entry_json in routing:
        new_session_key = new_ns + session_key[ns_len:]
        new_json = entry_json
        if entry_json:
            try:
                payload = json.loads(entry_json)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict):
                _rekey_entry(payload, old, new)
                new_json = json.dumps(payload, ensure_ascii=False)
        conn.execute(
            "UPDATE gateway_routing SET session_key = ?, entry_json = ? WHERE rowid = ?",
            (new_session_key, new_json, rowid),
        )
    return len(routing)


def _rekey_routing_peers(
    conn: sqlite3.Connection,
    old: str,
    new: str,
    old_ns: str,
    new_ns: str,
) -> None:
    ns_len = len(old_ns)
    conn.execute("UPDATE routing_peers SET profile_name = ? WHERE profile_name = ?", (new, old))
    conn.execute(
        "UPDATE routing_peers SET session_key = ? || substr(session_key, ?) "
        "WHERE substr(session_key, 1, ?) = ?",
        (new_ns, ns_len + 1, ns_len, old_ns),
    )
    for session_id, origin_json in conn.execute(
        "SELECT session_id, origin_json FROM routing_peers WHERE origin_json IS NOT NULL"
    ).fetchall():
        try:
            payload = json.loads(origin_json)
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and payload.get("profile") == old:
            payload["profile"] = new
            conn.execute(
                "UPDATE routing_peers SET origin_json = ? WHERE session_id = ?",
                (json.dumps(payload, ensure_ascii=False), session_id),
            )


def _rekey_binding_targets(conn: sqlite3.Connection, old: str, new: str) -> None:
    for sid, route in conn.execute("SELECT session_id, route FROM binding_targets WHERE route IS NOT NULL").fetchall():
        moved = _moved_key(route, old, new)
        if moved is not None:
            conn.execute("UPDATE binding_targets SET route = ? WHERE session_id = ?", (moved, sid))


class AuroraProfileIdentity:
    """Profile identity rewrite and purge on the host-local coordination store."""

    def __init__(self, local: LocalCoordination) -> None:
        self._local = local

    def rekey_profile(self, old_name: str, new_name: str) -> ProfileRekeyCounts:
        old, new = (old_name or "").strip(), (new_name or "").strip()
        if not old or not new or old == new:
            return ProfileRekeyCounts()
        self._local.ensure_writable()
        if not self._local.path.exists():
            return ProfileRekeyCounts(api_binding_receipts=0, local_policy_receipts=0)

        old_ns, new_ns = f"agent:{old}:", f"agent:{new}:"
        counts: dict[str, int] = {}

        def _do(conn: sqlite3.Connection) -> None:
            existing = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            opt_columns = _optional_table_columns(conn)

            # Collision checks BEFORE any write.
            _check_rekey_collisions(conn, existing, opt_columns, old, new, old_ns, new_ns)
            _rekey_scalar_tables(conn, existing, opt_columns, old, new, old_ns, new_ns, counts)

            if "gateway_routing" in existing:
                counts["gateway_routing"] = _rekey_gateway_routing(conn, old, new, old_ns, new_ns)
            if "routing_peers" in existing:
                _rekey_routing_peers(conn, old, new, old_ns, new_ns)
            if "binding_targets" in existing:
                _rekey_binding_targets(conn, old, new)
            if "state_meta" in existing:
                counts["api_binding_receipts"] = _rekey_session_receipts(conn, API_BINDING_PREFIX, old, new)
                counts["local_policy_receipts"] = _rekey_session_receipts(conn, POLICY_PREFIX, old, new)
            else:
                counts["api_binding_receipts"] = 0
                counts["local_policy_receipts"] = 0

        self._local.write(_do)
        return ProfileRekeyCounts(**counts)

    def purge_profile(self, profile: str) -> ProfilePurgeCounts:
        name = (profile or "").strip()
        if not name:
            return ProfilePurgeCounts()
        self._local.ensure_writable()
        if not self._local.path.exists():
            return ProfilePurgeCounts()

        ns, ns_len = f"agent:{name}:", len(f"agent:{name}:")
        counts: dict[str, int] = {}

        def _do(conn: sqlite3.Connection) -> None:
            existing = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            opt_columns = _optional_table_columns(conn)
            if "gateway_routing" in existing:
                counts["gateway_routing"] = conn.execute(
                    "DELETE FROM gateway_routing WHERE substr(session_key, 1, ?) = ?",
                    (ns_len, ns),
                ).rowcount
            if "gateway_heartbeats" in existing:
                counts["gateway_heartbeats"] = conn.execute(
                    "DELETE FROM gateway_heartbeats WHERE profile = ?", (name,),
                ).rowcount
            if "delivery_obligations" in existing:
                by_profile = (
                    "adapter_profile = ? OR "
                    if "adapter_profile" in opt_columns.get("delivery_obligations", set())
                    else ""
                )
                params = (time.time(), name, ns_len, ns) if by_profile else (time.time(), ns_len, ns)
                counts["delivery_obligations"] = conn.execute(
                    "UPDATE delivery_obligations SET state='abandoned', updated_at=? "
                    f"WHERE ({by_profile}substr(session_key, 1, ?) = ?) "
                    "AND state NOT IN ('delivered', 'abandoned')",
                    params,
                ).rowcount
            if "profile_name" in opt_columns.get("telegram_dm_topic_mode", set()):
                counts["telegram_dm_topic_mode"] = conn.execute(
                    "DELETE FROM telegram_dm_topic_mode WHERE profile_name = ?", (name,),
                ).rowcount
            binding_columns = opt_columns.get("telegram_dm_topic_bindings", set())
            if "session_key" in binding_columns:
                by_profile = "profile_name = ? OR " if "profile_name" in binding_columns else ""
                params = (name, ns_len, ns) if by_profile else (ns_len, ns)
                counts["telegram_dm_topic_bindings"] = conn.execute(
                    f"DELETE FROM telegram_dm_topic_bindings WHERE {by_profile}substr(session_key, 1, ?) = ?",
                    params,
                ).rowcount
            if "routing_peers" in existing:
                conn.execute(
                    "DELETE FROM routing_peers WHERE profile_name = ? OR substr(session_key, 1, ?) = ?",
                    (name, ns_len, ns),
                )

        self._local.write(_do)
        return ProfilePurgeCounts(**counts)
