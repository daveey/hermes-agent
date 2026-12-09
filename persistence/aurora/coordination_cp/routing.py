"""SQL-free gateway routes, peer recovery and Telegram topics.

Explicitly injected ProfileTransaction repository; no constructor activation or
local conversation/session emulation. Every mutation joins all seven clocks.

JSON5 extraction is iterative and bounded by the JSON1 container-depth limit;
numeric text conversion targets bundled SQLite3.53. Passing these routing
regressions alone is not permission to select the incomplete primary assembly.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping
from typing import Any

from ...authority.vocabulary import RETRY_HORIZON_S
from ...conversation.sessions import RECOVERABLE_END_REASONS
from ...core.artifacts import SessionArtifacts
from ...core.errors import PermanentStoreError
from ...core.identity import JsonValue
from ...gateway.routing import (
    PEER_RESET_END_REASONS, TOPIC_SCHEMA_META_KEY, NeverActivePrune,
    NeverActiveSession, OrphanReport, RecoveredPeerSession, TopicAlreadyLinked,
    TopicBinding, normalize_topic_profile_name, route_namespace,
)
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import LEGACY_PREFIX
from persistence.authority.metadata_keys import RETIRED_PREFIX
from persistence.gateway.route_fences import ROUTE_FENCE_PREFIX, route_fence_key
from .._coordination_payloads import _peer_to_recovered
from .json_extract import extract
from .json_numeric import real_text
from .profile_graph import ProfileSnapshot, ProfileTransaction
from . import selected_routing

__all__ = ['CPRouting']


def _object(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _extract(raw: Any, field: str) -> Any:
    """JSON1-compatible extraction; strict marker validity is separate."""
    try:
        return extract(raw, field)
    except (ValueError, TypeError, RecursionError, IndexError) as exc:
        raise PermanentStoreError('malformed JSON') from exc


def _id_text(value: Any) -> str:
    return real_text(value) if isinstance(value, float) else str(value)


def _valid_extract(raw: Any, field: str) -> Any:
    try:
        return extract(raw, field, strict=True)
    except (PermanentStoreError, ValueError, TypeError, RecursionError):
        return None


def _truth(value: Any) -> bool:
    # SQLite boolean conversion is a NUMERIC cast, not Python truthiness. In
    # particular "false", "[]", and "{}" are false, but " 1tail" is true.
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    match = re.match(r'^[\t\n\v\f\r ]*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)', value, re.ASCII)
    return bool(match and float(match[1]) != 0)


def _old(raw: Any, cutoff: float) -> bool:
    value = _valid_extract(raw, 'retired_at')
    # json_extract has no column affinity: TEXT is greater than every number.
    return isinstance(value, (int, float)) and value < cutoff


def _retired(state: ProfileSnapshot, key: str, entry: str, now: float) -> bool:
    sid = _extract(entry, 'session_id')
    if sid is None:
        return False
    # SQLite concatenation stringifies numeric JSON scalars, including bools.
    sid = _id_text(sid)
    ns = route_namespace(key)
    meta = {row['key']: row['value'] for row in state.authority['receipts']}
    own_key = RETIRED_PREFIX + sid
    if own_key in meta and (ns == 'main' or _valid_extract(meta[own_key], 'own') is None):
        return True
    fence = route_fence_key(ns, sid)
    return fence in meta and not (_truth(_valid_extract(meta[fence], 'expires')) and _old(meta[fence], now - RETRY_HORIZON_S))


def _put(rows: list[dict[str, Any]], key: str, value: str) -> None:
    old = next((row for row in rows if row['key'] == key), None)
    if old is None:
        rows.append({'key': key, 'value': value})
    else:
        old['value'] = value


def _prepare(state: ProfileSnapshot) -> None:
    _put(state.authority['receipts'], TOPIC_SCHEMA_META_KEY, '3')
    _put(state.metadata['entries'], TOPIC_SCHEMA_META_KEY, json.dumps('3'))


def _binding(row: dict[str, Any] | None) -> TopicBinding | None:
    return TopicBinding(**row) if row is not None else None


def _topic_key(profile_name: str, chat_id: str, thread_id: str | None = None) -> tuple[str, ...]:
    key = (normalize_topic_profile_name(profile_name), str(chat_id))
    return key if thread_id is None else (*key, str(thread_id))


def _matches(row: dict[str, Any], key: tuple[str, ...]) -> bool:
    return tuple(row[name] for name in ('profile_name', 'chat_id', 'thread_id')[:len(key)]) == key


class CPRouting:
    def __init__(self, transaction: ProfileTransaction) -> None:
        self._transaction = transaction

    def replace_selected_routing_entries(self, entries: Mapping[str, str], *,
            selected: Mapping[str, str], epoch: int, routing_scope: str = '') -> set[str]:
        """Rewrite only explicit original session/key pairs, never a whole index."""
        return selected_routing.replace(self._transaction, entries, selected=selected,
            epoch=epoch, routing_scope=routing_scope, retired=_retired)

    def upsert_routing_entry(self, session_key: str, entry_json: str, *, routing_scope: str = '') -> None:
        if not session_key or not entry_json:
            return
        now = time.time()
        def reduce(state: ProfileSnapshot) -> None:
            if _retired(state, session_key, entry_json, now):
                return
            rows = state.authority['routing']
            row = next((r for r in rows if (r['scope'], r['session_key']) == (routing_scope, session_key)), None)
            if row is None:
                rows.append(dict(scope=routing_scope, session_key=session_key, entry_json=entry_json, updated_at=now))
            else:
                row.update(entry_json=entry_json, updated_at=now)
        self._transaction.run(reduce, write=True)

    def replace_routing_entries(self, entries: Mapping[str, str], *, routing_scope: str = '') -> set[str]:
        now = time.time()
        wanted = [(k, v) for k, v in entries.items() if k and v]
        def reduce(state: ProfileSnapshot) -> set[str]:
            rejected = set()
            state.authority['routing'] = [r for r in state.authority['routing'] if r['scope'] != routing_scope]
            for key, entry in wanted:
                if _retired(state, key, entry, now):
                    rejected.add(key)
                else:
                    state.authority['routing'].append(dict(scope=routing_scope, session_key=key, entry_json=entry, updated_at=now))
            return rejected
        return self._transaction.run(reduce, write=True)

    def fence_retired_routes(self, session_ids: Iterable[str], *, namespace: str, expiring: Iterable[str] = ()) -> None:
        ids = sorted({str(sid) for sid in session_ids if sid})
        if not ids:
            return
        expiring_set, now = set(expiring), time.time()
        def reduce(state: ProfileSnapshot) -> None:
            rows = state.authority['receipts']
            rows[:] = [r for r in rows if not (r['key'].startswith(ROUTE_FENCE_PREFIX)
                       and _old(r['value'], now - RETRY_HORIZON_S) and _truth(_valid_extract(r['value'], 'expires')))]
            for sid in ids:
                for ns in sorted({namespace, 'main'}):
                    key = route_fence_key(ns, sid)
                    old = next((r for r in rows if r['key'] == key), None)
                    expires = sid in expiring_set
                    if expires and old is not None and not _truth(_valid_extract(old['value'], 'expires')):
                        continue
                    value = {'retired_at': now, **({'expires': True} if expires else {})}
                    _put(rows, key, json.dumps(value))
            targets = set(ids)
            def keep(row: dict[str, Any]) -> bool:
                sid = _object(row['entry_json']).get('session_id')
                return not (isinstance(sid, str) and sid in targets and route_namespace(row['session_key']) in {namespace, 'main'})
            state.authority['routing'] = [r for r in state.authority['routing'] if keep(r)]
        self._transaction.run(reduce, write=True)

    def record_session_peer(
        self, session_id: str, *, source: str, user_id: str | None = None,
        session_key: str | None = None, chat_id: str | None = None, chat_type: str | None = None,
        thread_id: str | None = None, display_name: str | None = None, origin_json: str | None = None,
        include_compression_ancestors: bool = False, messaging_lane: bool = False,
        transport_profile: str | None = None,
    ) -> None:
        if not session_id or not session_key:
            return
        now = time.time()
        def reduce(state: ProfileSnapshot) -> None:
            rows = state.authority['peers']
            row = next((r for r in rows if r['session_id'] == session_id), None)
            values = dict(session_key=session_key, source=source, user_id=user_id, chat_id=chat_id,
                          chat_type=chat_type, thread_id=thread_id)
            optional = dict(display_name=display_name, origin_json=origin_json, transport_profile=transport_profile)
            if row is not None:
                row.update(values, last_activity_at=now, **{k: v for k, v in optional.items() if v is not None})
            elif not include_compression_ancestors:
                rows.append(dict(session_id=session_id, **values, **optional, created_source=source,
                                 profile_name=None, started_at=now, last_activity_at=None, ended_at=None, end_reason=None))
            if include_compression_ancestors and messaging_lane:
                doomed = set()
                for receipt in state.authority['receipts']:
                    if receipt['key'].startswith(POLICY_PREFIX):
                        value = _object(receipt['value'])
                        entry = value.get('entry')
                        if isinstance(entry, dict) and entry.get('session_id') == session_id and value.get('route') != session_key:
                            doomed.update((receipt['key'], LEGACY_PREFIX + receipt['key'][len(POLICY_PREFIX):]))
                state.authority['receipts'] = [r for r in state.authority['receipts'] if r['key'] not in doomed]
        self._transaction.run(reduce, write=True)

    def adopt_orphan(self, orphan_id: str, donor_id: str) -> bool:
        if not orphan_id or not donor_id or orphan_id == donor_id:
            return False
        self._transaction.ensure_open(write=True)
        return False

    def prune_never_active(self, *, older_than_days: float, artifacts: SessionArtifacts | None = None, media_root: str) -> NeverActivePrune:
        del artifacts, media_root
        if older_than_days < 0:
            raise ValueError(f'older_than_days must be >= 0, got {older_than_days!r}')
        self._transaction.ensure_open(write=True)
        return NeverActivePrune(0, 0, 0, (), ())

    def sweep_routing_entries_for_sessions(self, session_ids: Iterable[str]) -> int:
        targets = {str(sid) for sid in session_ids if sid}
        if not targets:
            return 0
        def reduce(state: ProfileSnapshot) -> int:
            rows = state.authority['routing']
            before = len(rows)
            rows[:] = [r for r in rows if not any(_object(r['entry_json']).get('session_id') == sid for sid in targets)]
            return before - len(rows)
        return self._transaction.run(reduce, write=True)

    def prepare_topic_storage(self) -> None:
        self._transaction.run(_prepare, write=True)

    def enable_topic_mode(self, *, chat_id: str, user_id: str, profile_name: str = 'default',
                          has_topics_enabled: bool | None = None, allows_users_to_create_topics: bool | None = None) -> None:
        now, key = time.time(), _topic_key(profile_name, chat_id)
        def reduce(state: ProfileSnapshot) -> None:
            _prepare(state)
            row = next((r for r in state.topics['modes'] if _matches(r, key)), None)
            values = dict(user_id=str(user_id), enabled=1, updated_at=now, capability_checked_at=now,
                          has_topics_enabled=None if has_topics_enabled is None else int(bool(has_topics_enabled)),
                          allows_users_to_create_topics=None if allows_users_to_create_topics is None else int(bool(allows_users_to_create_topics)))
            if row is None:
                state.topics['modes'].append(dict(profile_name=key[0], chat_id=key[1], activated_at=now,
                                                 intro_message_id=None, pinned_message_id=None, **values))
            else:
                row.update(values)
        self._transaction.run(reduce, write=True)

    def disable_topic_mode(self, *, chat_id: str, profile_name: str = 'default', clear_bindings: bool = True) -> None:
        now, key = time.time(), _topic_key(profile_name, chat_id)
        def reduce(state: ProfileSnapshot) -> None:
            for row in state.topics['modes']:
                if _matches(row, key):
                    row.update(enabled=0, updated_at=now)
            if clear_bindings:
                state.topics['bindings'] = [r for r in state.topics['bindings'] if not _matches(r, key)]
        self._transaction.run(reduce, write=True)

    def delete_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = 'default') -> int:
        now, key = time.time(), _topic_key(profile_name, chat_id, thread_id)
        def reduce(state: ProfileSnapshot) -> int:
            rows = state.topics['bindings']
            before = len(rows)
            rows[:] = [r for r in rows if not _matches(r, key)]
            deleted = before - len(rows)
            if deleted and not any(_matches(r, key[:2]) for r in rows):
                for row in state.topics['modes']:
                    if _matches(row, key[:2]):
                        row.update(enabled=0, updated_at=now)
            return deleted
        return self._transaction.run(reduce, write=True)

    def bind_topic(self, *, chat_id: str, thread_id: str, user_id: str, session_key: str,
                   session_id: str, managed_mode: str = 'auto', profile_name: str = 'default',
                   expected_session_id: str | None = None, move_session: bool = False) -> bool:
        now, key = time.time(), _topic_key(profile_name, chat_id, thread_id)
        sid = str(session_id)
        def reduce(state: ProfileSnapshot) -> bool:
            _prepare(state)
            rows = state.topics['bindings']
            current = next((r for r in rows if _matches(r, key)), None)
            if expected_session_id is not None and (current is None or current['session_id'] != str(expected_session_id)):
                return False
            existing = next((r for r in rows if r['session_id'] == sid), None)
            if existing is not None and not _matches(existing, key):
                if not move_session or existing['profile_name'] != key[0]:
                    raise TopicAlreadyLinked(sid)
                rows.remove(existing)
            values = dict(user_id=str(user_id), session_key=str(session_key), session_id=sid, managed_mode=managed_mode, updated_at=now)
            if current is None:
                rows.append(dict(profile_name=key[0], chat_id=key[1], thread_id=key[2], linked_at=now, **values))
            else:
                current.update(values)
            return True
        return self._transaction.run(reduce, write=True)

    def route_retired(self, session_key: str, entry_json: str) -> bool:
        now = time.time()
        return self._transaction.run(lambda state: _retired(state, session_key, entry_json, now), write=False)

    def load_routing_entries(self, *, routing_scope: str = '') -> dict[str, str]:
        if self._transaction.paginated:
            from .routing_pages import load
            return load(self._transaction, routing_scope)
        return self._transaction.run(lambda state: {r['session_key']: r['entry_json'] for r in state.authority['routing'] if r['scope'] == routing_scope}, write=False)

    def routing_entry_for_session(self, session_id: str) -> Mapping[str, JsonValue] | None:
        def reduce(state: ProfileSnapshot) -> Mapping[str, JsonValue] | None:
            for row in state.authority['routing']:
                entry = _object(row['entry_json'])
                if entry.get('session_id') == session_id:
                    return entry
            return None
        return self._transaction.run(reduce, write=False)

    def latest_session_for_peer(self, *, source: str, user_id: str | None = None,
                                session_key: str | None = None, chat_id: str | None = None,
                                chat_type: str | None = None, thread_id: str | None = None) -> RecoveredPeerSession | None:
        if not session_key:
            return None
        def reduce(state: ProfileSnapshot) -> dict[str, Any] | None:
            rows = state.authority['peers']
            def activity(row: dict[str, Any]) -> float:
                return row['started_at'] if row['last_activity_at'] is None else row['last_activity_at']
            def choose(candidates: list[dict[str, Any]], same: Any) -> dict[str, Any] | None:
                candidates = [r for r in candidates if (r['ended_at'] is None or r['end_reason'] in RECOVERABLE_END_REASONS)
                              and not any(b['ended_at'] is not None and b['end_reason'] in PEER_RESET_END_REASONS
                                          and same(b, r) and b['ended_at'] > activity(r) for b in rows)]
                candidates.sort(key=activity, reverse=True)
                return candidates[0] if candidates else None
            exact = choose([r for r in rows if r['source'] == source and r['session_key'] == session_key],
                           lambda b, r: b['source'] == r['source'] and b['session_key'] == r['session_key'])
            if exact is not None or chat_id is None or chat_type is None:
                return exact
            fields = ('user_id', 'chat_id', 'chat_type', 'thread_id')
            def identity(row: dict[str, Any]) -> tuple[Any, ...]:
                return (row['source'], *(row[f] or '' for f in fields))
            target = (source, user_id or '', chat_id or '', chat_type or '', thread_id or '')
            return choose([r for r in rows if identity(r) == target], lambda b, r: identity(b) == identity(r))
        selected = self._transaction.run(reduce, write=False)
        # SessionRecord includes richer immutable value types; construct it only
        # after the transaction has validated/detached the selected wire row.
        return _peer_to_recovered(selected) if selected is not None else None  # type: ignore[arg-type]

    def session_for_origin(self, *, platform: str, chat_id: str, thread_id: str | None = None, user_id: str | None = None) -> str | None:
        if not platform or chat_id in (None, ''):
            return None
        # SQLite LOWER is ASCII-only, not Python Unicode lower/casefold.
        lower = lambda value: value.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
        def reduce(state: ProfileSnapshot) -> str | None:
            rows = [r for r in state.authority['peers'] if lower(r['source']) == lower(platform)
                    and r['session_key'] is not None and r['chat_id'] == str(chat_id) and r['ended_at'] is None
                    and (thread_id is None or (r['thread_id'] or '') == str(thread_id))]
            rows.sort(key=lambda r: r['started_at'], reverse=True)
            if not rows:
                return None
            if user_id:
                exact = [r for r in rows if str(r['user_id'] or '') == str(user_id)]
                if exact:
                    return str(exact[0]['session_id'])
                if len(rows) > 1:
                    return None
            elif len({str(r['user_id'] or '').strip() for r in rows} - {''}) > 1:
                return None
            return str(rows[0]['session_id'])
        return self._transaction.run(reduce, write=False)

    def orphaned_sessions(self, *, max_gap_s: float | None = None) -> tuple[OrphanReport, ...]:
        del max_gap_s
        self._transaction.ensure_open()
        return ()

    def never_active_keyed_sessions(self, *, older_than_days: float) -> tuple[NeverActiveSession, ...]:
        if older_than_days < 0:
            raise ValueError(f'older_than_days must be >= 0, got {older_than_days!r}')
        self._transaction.ensure_open()
        return ()

    def is_topic_mode_enabled(self, *, chat_id: str, user_id: str, profile_name: str = 'default') -> bool:
        key = _topic_key(profile_name, chat_id)
        return self._transaction.run(lambda state: any(_matches(r, key) and r['user_id'] == str(user_id) and bool(r['enabled']) for r in state.topics['modes']), write=False)

    def get_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = 'default') -> TopicBinding | None:
        key = _topic_key(profile_name, chat_id, thread_id)
        return self._transaction.run(lambda state: _binding(next((r for r in state.topics['bindings'] if _matches(r, key)), None)), write=False)

    def list_topic_bindings_for_chat(self, *, chat_id: str, profile_name: str = 'default') -> tuple[TopicBinding, ...]:
        key = _topic_key(profile_name, chat_id)
        return self._transaction.run(lambda state: tuple(TopicBinding(**r) for r in sorted(
            (r for r in state.topics['bindings'] if _matches(r, key)), key=lambda r: r['updated_at'], reverse=True)), write=False)

    def get_topic_binding_for_session(self, *, session_id: str) -> TopicBinding | None:
        return self._transaction.run(lambda state: _binding(next((r for r in state.topics['bindings'] if r['session_id'] == str(session_id)), None)), write=False)

    def is_session_linked_to_topic(self, *, session_id: str) -> bool:
        return self.get_topic_binding_for_session(session_id=session_id) is not None
