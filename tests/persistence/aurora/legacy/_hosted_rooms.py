"""Host-local hosted-room repositories on ``aurora-coordination.db``.

Reuses the battle-tested SQLite hosted-room repositories directly over ``LocalCoordination``'s
store adapter (zero ``sessions`` table, zero ``REFERENCES sessions(id)`` foreign keys). Only the
two member-session verbs on ``AuroraHostedRooms`` are adapted to a dedicated local table
``hosted_room_member_sessions``, and epoch-fenced verbs sync the monotonic local epoch fence.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from persistence.authority.vocabulary import OwnerRule
from persistence.conversation.sessions import TitleConflict, sanitize_title
from persistence.core.errors import FenceStale, StaleFenceKind
from persistence.core.identity import JsonValue, SessionId
from persistence.gateway.hosted_rooms import HostedMemberGuard, HostedOwnerClaim, HostedPlacement, HostedRoomRefusal
from tests._fixtures.persistence_sqlite.gateway.hosted_room_attachments import SQLiteHostedRoomAttachmentRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_driver import SQLiteHostedRoomDriverRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_peers import SQLiteHostedRoomPeerRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_policy import SQLiteHostedRoomPolicyRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_room_replicas import SQLiteHostedRoomReplicaRepository
from tests._fixtures.persistence_sqlite.gateway.hosted_rooms import OWNER_PREFIX, TRANSPORT_PREFIX, SQLiteHostedRoomRepository, _attempt_home_key, _attempt_homes, _member_authorized_locked, _member_homes_key, _ROOM_SESSION_CONFLICT, _ROOM_TITLE_CONFLICT, _STOPPING
from tests.persistence.aurora.legacy._local import LocalCoordination, ensure_runtime_epoch_table, ensure_state_meta_table, table_exists

__all__ = [
    "AuroraHostedRoomAttachments",
    "AuroraHostedRoomDriver",
    "AuroraHostedRoomPeers",
    "AuroraHostedRoomPolicy",
    "AuroraHostedRoomReplicas",
    "AuroraHostedRooms",
]


def _ensure_member_sessions_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS hosted_room_member_sessions ("
        "session_id TEXT PRIMARY KEY, "
        "source TEXT NOT NULL DEFAULT 'bot_room', "
        "title TEXT, "
        "hidden INTEGER NOT NULL DEFAULT 1, "
        "started_at REAL NOT NULL)"
    )


def _ensure_meta_tables(conn: sqlite3.Connection) -> None:
    ensure_state_meta_table(conn)
    ensure_runtime_epoch_table(conn)


class AuroraHostedRooms(SQLiteHostedRoomRepository):
    """Hosted rooms on ``aurora-coordination.db`` with zero ``sessions`` table dependency."""

    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]

    def _prepare_meta(self, *, epoch: int | None = None) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            _ensure_meta_tables(conn)
            if epoch is not None:
                self._local.check_epoch(conn, epoch, write=True)

        self._local.write(_do)

    # ── epoch-fenced and state_meta writes ──────────────────────────────────

    def claim_owner(self, *, epoch: int, room_id: str, actor: str, owner: OwnerRule | None) -> None:
        self._prepare_meta(epoch=epoch)
        super().claim_owner(epoch=epoch, room_id=room_id, actor=actor, owner=owner)

    def bind_transport(self, *, epoch: int, session_id: str, binding: str) -> None:
        self._prepare_meta(epoch=epoch)
        super().bind_transport(epoch=epoch, session_id=session_id, binding=binding)

    def create_room(
        self,
        *,
        placement: HostedPlacement,
        room_id: str,
        name: str,
        members: Sequence[Mapping[str, JsonValue]],
        authority_gateway_id: str,
        owner: HostedOwnerClaim | None = None,
        now: float | None = None,
    ) -> Mapping[str, JsonValue]:
        if owner is not None:
            if placement != "profile":
                raise ValueError("an owner claim requires placement='profile'")
            self._prepare_meta(epoch=owner.epoch)
        return super().create_room(
            placement=placement,
            room_id=room_id,
            name=name,
            members=members,
            authority_gateway_id=authority_gateway_id,
            owner=owner,
            now=now,
        )

    def record_member_home(self, *, room_id: str, member_id: str, home: str) -> None:
        self._prepare_meta()
        super().record_member_home(room_id=room_id, member_id=member_id, home=home)

    def record_attempt_home(
        self, *, room_id: str, member_id: str, task_id: str, generation: int, home: str,
    ) -> None:
        self._prepare_meta()
        super().record_attempt_home(
            room_id=room_id, member_id=member_id, task_id=task_id, generation=generation, home=home,
        )

    def import_fenced_rooms(
        self,
        *,
        epoch: int | None,
        room_ids: Collection[str],
        owner: str,
        local_gateway_id: str,
        handoff_gateway_id: str,
        now: float | None = None,
    ) -> int:
        self._prepare_meta(epoch=epoch)
        return super().import_fenced_rooms(
            epoch=epoch,
            room_ids=room_ids,
            owner=owner,
            local_gateway_id=local_gateway_id,
            handoff_gateway_id=handoff_gateway_id,
            now=now,
        )

    # ── member-session verbs (stored locally without a sessions table) ──────

    def label_room_session(self, *, epoch: int, session_id: str, title: str) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            self._local.check_epoch(conn, epoch, write=True)
            _ensure_member_sessions_table(conn)
            holder = conn.execute(
                "SELECT session_id FROM hosted_room_member_sessions WHERE title=? AND session_id!=?",
                (title, session_id),
            ).fetchone()
            if holder is not None:
                raise TitleConflict(title, SessionId(str(holder[0])))
            conn.execute(
                "INSERT INTO hosted_room_member_sessions(session_id, source, title, hidden, started_at) "
                "VALUES (?, 'bot_room', ?, 1, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET title=excluded.title, hidden=1",
                (session_id, title, time.time()),
            )

        self._local.write(_do)

    def ensure_room_member_session(self, *, session_id: str, title: str) -> str:
        def _do(conn: sqlite3.Connection) -> str:
            _ensure_member_sessions_table(conn)
            row = conn.execute(
                "SELECT session_id, title, source FROM hosted_room_member_sessions WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if row is not None:
                if row["title"] != title or row["source"] != "bot_room":
                    raise HostedRoomRefusal(_ROOM_SESSION_CONFLICT)
                return session_id
            clean_title = sanitize_title(title)
            conflict = conn.execute(
                "SELECT session_id FROM hosted_room_member_sessions WHERE title=? AND session_id!=?",
                (clean_title, session_id),
            ).fetchone()
            if conflict is not None:
                raise HostedRoomRefusal(_ROOM_TITLE_CONFLICT)
            conn.execute(
                "INSERT INTO hosted_room_member_sessions(session_id, source, title, hidden, started_at) "
                "VALUES (?, 'bot_room', ?, 1, ?)",
                (session_id, clean_title, time.time()),
            )
            return session_id

        return self._local.write(_do)

    # ── safe reads when coordination DB or state_meta has not been created yet ─

    def owner(self, room_id: str) -> str | None:
        def _read(conn: sqlite3.Connection) -> str | None:
            row = conn.execute("SELECT value FROM state_meta WHERE key=?", (OWNER_PREFIX + room_id,)).fetchone()
            return None if row is None else str(row[0])

        return self._local.read(_read, default=None)

    def owned_rooms(self) -> frozenset[str]:
        def _read(conn: sqlite3.Connection) -> frozenset[str]:
            return frozenset(
                str(r[0])[len(OWNER_PREFIX):]
                for r in conn.execute("SELECT key FROM state_meta WHERE key LIKE ?", (OWNER_PREFIX + "%",))
            )

        return self._local.read(_read, default=frozenset())

    def member_homes(self, *, room_id: str, member_id: str) -> tuple[str, ...]:
        def _read(conn: sqlite3.Connection) -> tuple[str, ...]:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key=?", (_member_homes_key(room_id, member_id),),
            ).fetchone()
            return tuple(json.loads(row[0])) if row is not None else ()

        return self._local.read(_read, default=())

    def attempt_home(self, *, room_id: str, member_id: str, task_id: str, generation: int) -> str | None:
        def _read(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key=?",
                (_attempt_home_key(room_id, member_id, task_id, generation),),
            ).fetchone()
            return None if row is None else str(row[0])

        return self._local.read(_read, default=None)

    def stopping_attempt_homes(self, *, room_id: str, member_id: str) -> tuple[str, ...]:
        def _read(conn: sqlite3.Connection) -> tuple[str, ...]:
            found = _attempt_homes(conn, room_id, member_id, _STOPPING)
            return tuple(dict.fromkeys(home for home, live in found.values() if live))

        return self._local.read(_read, default=())

    def transport_binding(self, session_id: str) -> str | None:
        def _read(conn: sqlite3.Connection) -> str | None:
            row = conn.execute("SELECT value FROM state_meta WHERE key=?", (TRANSPORT_PREFIX + session_id,)).fetchone()
            return None if row is None else str(row[0])

        return self._local.read(_read, default=None)

    def member_authorized(self, guard: HostedMemberGuard, *, epoch: int, operation: str) -> bool:
        if type(epoch) is not int or epoch < 1:
            raise FenceStale(StaleFenceKind.STALE_EPOCH, "runtime_epoch", "singleton")

        def _read(conn: sqlite3.Connection) -> bool:
            self._local.check_epoch(conn, epoch, write=False)
            if not table_exists(conn, "state_meta") or not table_exists(conn, "hosted_rooms"):
                return False
            return _member_authorized_locked(conn, guard, operation=operation)

        return self._local.read(_read, default=False)


class AuroraHostedRoomPeers(SQLiteHostedRoomPeerRepository):
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]


class AuroraHostedRoomReplicas(SQLiteHostedRoomReplicaRepository):
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]


class AuroraHostedRoomDriver(SQLiteHostedRoomDriverRepository):
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]


class AuroraHostedRoomPolicy(SQLiteHostedRoomPolicyRepository):
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]


class AuroraHostedRoomAttachments(SQLiteHostedRoomAttachmentRepository):
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        super().__init__(local.store_adapter())  # type: ignore[arg-type]
