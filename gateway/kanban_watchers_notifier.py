"""Kanban notifier: claim terminal task events per subscription and deliver them.

``GatewayKanbanWatchersMixin._kanban_notifier_watcher`` owns the loop and
the GC cadence; the per-tick claim (``_notifier_collect``) and the
per-subscription delivery (``_KanbanNotification``) live here.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import sqlite3
import time
from functools import partial
from pathlib import Path
import weakref
from typing import Any, Callable, Optional

from agent.i18n import t

from gateway.kanban_watchers_common import _to_thread_process_service, logger
from gateway.kanban_notification_schedule import PassReport
from hermes_cli import loop_accounting as _la
from gateway.wake import session_owned_by_profile
from hermes_cli.kanban_block_notice import coalesce_superseded_blocks


def _kbc():
    from hermes_cli import kanban_db_connect
    return kanban_db_connect


def _kbn():
    from hermes_cli import kanban_db_notify
    return kanban_db_notify


def _pin_first():
    """Machine-flow board resolution: env pins outrank the enumerated slug.

    The slug here came from ``list_boards()``, not from a user — on a box whose
    env pins ``HERMES_KANBAN_DB`` every board must resolve to the pinned file
    or the notifier reads per-slug DBs nobody writes (see
    ``kanban_db.pin_first_board_resolution``)."""
    from hermes_cli import kanban_db
    return kanban_db.pin_first_board_resolution()

# "status" covers dashboard drag-drop and `_set_status_direct()`.
# ``review_requested`` wakes the origin like a block but is not one;
# the task is not archived so later review cycles keep notifying.
# ``quota_episode_notice`` (third consecutive quota requeue) is a passive notice: it never wakes the origin,
# whose own turn would land on the same exhausted provider. ``worker_repin_notice`` (no pool worker can run the
# card; hermes_cli.kanban_repin_notice) is passive too: it tells the creator the repin command, never runs it.
# ``dependency_parent_unclaimed`` (hermes_cli.kanban_parent_unclaimed) wakes the waiting chat: it must act on the
# parent that cannot start (bump, re-place, do it here), not answer "ready but not started" when asked. [daveey]
# ``chat_wait_unclaimed`` (hermes_cli.kanban_chat_wait) does the same for a card the chat waits on directly.
TERMINAL_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out", "status", "archived", "unblocked", "block_loop_detected", "review_requested", "changes_requested", "quota_episode_notice", "worker_repin_notice", "dependency_parent_unclaimed", "chat_wait_unclaimed", "request_withdrawn", "resolved_check_broken", "resolved_check_lost")
# Kinds that hand a decision back to the origin, which must take a turn.
# status/archived/unblocked are bookkeeping.
_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected", "dependency_parent_unclaimed", "chat_wait_unclaimed", "request_withdrawn", "failure_finalized", "resolved_check_broken", "resolved_check_lost")
TERMINAL_KINDS = (*TERMINAL_KINDS, "failure_finalized", "spend_budget_decision_ready", "park_progress_notice")
_WAKE_KINDS = (*_WAKE_KINDS, "park_progress_notice")
_WAKE_KINDS = (*_WAKE_KINDS, "spend_budget_decision_ready")
# ``decision_requested`` (hermes_cli.kanban_decision_ask): a card parked on its orchestrator's answer.
TERMINAL_KINDS = (*TERMINAL_KINDS, "parent_held", "decision_requested", "wake_probe_unproven_notice")
_WAKE_KINDS = (*_WAKE_KINDS, "parent_held", "decision_requested")


def diagnostic_event(ev) -> bool:
    """Infrastructure attention is distinct from an explicit owner decision."""
    if ev.kind in {"failure_finalized", "crashed", "timed_out", "gave_up", "quota_episode_notice"}:
        return True
    if ev.kind in {"blocked", "block_loop_detected"}:
        return (ev.payload or {}).get("kind") != "needs_input"
    return ev.kind == "status" and (ev.payload or {}).get("status") in {"blocked", "triage"}
# Consecutive send failures (adapter raised OR reported SendResult(success=False))
# before a sub is dropped as a dead chat. 12 ≈ 60s at the 5s cadence: a transient
# API outage must not permanently unsubscribe a live review-gate channel.
# Subscriptions are removed only when the task reaches the irreversible archived status. ``done`` is
# reversible in review/controller flows, so removing its subscription would silence a later reopen. We used
# to also unsub on any terminal event kind (gave_up / crashed / timed_out / blocked), but that silently
# dropped the user out of the loop whenever the dispatcher respawned the task: a worker that crashes, gets
# reclaimed, runs again, and crashes a second time would only notify on the first crash because the
# subscription was deleted after the first event. Same shape as the reblock-after-unblock cycle that PR
# #22941 fixed for `blocked`. Keeping the subscription alive until the task is archived lets the cursor
# (advanced atomically by claim_unseen_events_for_sub) handle dedup, and any retry-loop event reaches the
# user. Per-subscription send-failure counter. Adapter.send raising means the chat is dead (deleted, bot
# kicked, etc.) — after N consecutive send failures the sub is dropped so we don't spin against a dead chat
# every 5 seconds forever. A genuinely dead chat still drops, just ~60s later — a fine trade for an
# unattended gate where a false drop means silent work pileup.
MAX_SEND_FAILURES = 12

_LOCAL_PATH_RE = re.compile(r"(?<![\w:/])(?:/(?:Users|home|private|tmp|var|etc|workspace)/[^\s,;]+|" r"[A-Za-z]:\\[^\s,;]+)")


def _safe_review_reason(value: Any, limit: int = 160) -> str:
    """Return a mobile-friendly review reason safe for external delivery."""
    from agent.redact import redact_sensitive_text

    reason = redact_sensitive_text("" if value is None else str(value), force=True, redact_url_credentials=True)
    reason = " ".join(_LOCAL_PATH_RE.sub("[local path]", reason).split())
    if len(reason) > limit:
        reason = reason[: limit - 1].rstrip() + "…"
    return reason


def _wake_scope_id(adapter: Any, sub: dict) -> Optional[str]:
    """Return the tenant scope (Slack workspace) a subscription's wake keys to.

    ``build_session_key()`` includes ``scope_id`` on multi-tenant platforms,
    so the wake must carry the same scope as inbound messages. Persisted
    ``delivery_metadata`` wins (it records the creating scope); the adapter's
    live chat → scope map only covers rows without metadata. ``None`` means
    unscoped, matching an unscoped platform's key.
    """
    delivery_meta = sub.get("delivery_metadata")
    if isinstance(delivery_meta, dict):
        for key in ("scope_id", "guild_id", "slack_team_id", "team_id"):
            value = delivery_meta.get(key)
            if value:
                return str(value)
    resolver = getattr(adapter, "scope_id_for_chat", None)
    if not callable(resolver):
        return None
    try:
        resolved = resolver(str(sub.get("chat_id") or ""))
    except Exception as exc:
        # An adapter-side lookup failure yields no scope, never an error.
        logger.debug("kanban notifier: scope lookup failed for chat %s: %s", sub.get("chat_id"), exc, exc_info=True)
        return None
    return str(resolved) if resolved else None


_ANCHORLESS_WARNED: set[tuple] = set()

# Chat types whose ``chat_id`` is the thread's own id, not the conversation it lives in: only those
# rows need a recorded ``parent_chat_id`` to be placed under a channel-level route.
_THREAD_CHAT_TYPES = frozenset({"thread", "forum", "forum_post", "forum-post", "topic"})


def _chat_type_of(sub: dict, metadata: dict) -> str:
    """The subscription's chat type, normalized; ``""`` when the row records none."""
    return str(sub.get("chat_type") or metadata.get("chat_type") or "").strip().lower()


def _warn_anchorless_thread_sub_once(sub: dict, platform: str) -> None:
    """A thread-shaped subscription without ``parent_chat_id`` cannot match a channel-level
    ``profile_routes`` entry, so the fail-closed route gate skips it on every tick. Say so ONCE per
    row at WARNING — a subscription that can never deliver was invisible below DEBUG (#110919)."""
    metadata = sub.get("delivery_metadata") or {}
    thread_like = bool(sub.get("thread_id")) or _chat_type_of(sub, metadata) in _THREAD_CHAT_TYPES
    if not thread_like or metadata.get("parent_chat_id"):
        return
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _ANCHORLESS_WARNED:
        return
    _ANCHORLESS_WARNED.add(key)
    logger.warning(
        "kanban notifier: subscription for %s on %s thread %s has no parent_chat_id anchor and matched no "
        "profile route; it will not be delivered. Re-subscribe with `hermes kanban notify-subscribe ... "
        "--parent-chat-id <channel id> [--guild-id <guild id>]`.",
        sub.get("task_id"), platform, sub.get("chat_id"),
    )


_UNROUTABLE_WARNED: set[tuple] = set()


def _warn_unroutable_sub_once(sub: dict, platform: Any, message: str, *extra_args: Any) -> None:
    """A routed subscription the credential gate fail-closes is a permanent dead-end: delivery
    rewinds every tick with only a DEBUG line. Say so ONCE per row at WARNING, mirroring
    ``_warn_anchorless_thread_sub_once`` (#115460)."""
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _UNROUTABLE_WARNED:
        return
    _UNROUTABLE_WARNED.add(key)
    logger.warning(message, sub.get("task_id"), getattr(platform, "value", platform),
                   sub.get("chat_id"), *extra_args)


def _platform_names(mapping: Any) -> set[str]:
    """Lower-cased platform names of an adapters mapping (Platform enums or strings)."""
    return {getattr(platform, "value", str(platform)).lower() for platform in mapping}


def _adapter_for_subscription(runner: Any, platform: Any, sub: dict, owner_profile: Optional[str]) -> Any:
    """Resolve a durable route without turning a missing secondary bot into primary authority."""
    adapter = runner._authorization_adapter(platform, owner_profile)
    config = getattr(runner, "config", None)
    if not getattr(config, "multiplex_profiles", False):
        return adapter
    primary = runner.adapters.get(platform)
    if adapter is not None and adapter is not primary:
        return adapter
    profile = owner_profile or getattr(runner, "_kanban_notifier_profile", None)
    primary_profile = getattr(runner, "_primary_profile_name", None) or runner._active_profile_name()
    profile = profile or primary_profile
    # A profile holding its OWN adapter for this platform is an independent credential boundary —
    # ``_authorization_adapter`` already answered for it, so the primary never stands in. Adapters
    # on OTHER platforms do not gate this one: the primary bot is the only credential serving the
    # pinned chat, for inbound turns and for these notifications alike (#115460).
    own_adapters = (getattr(runner, "_profile_adapters", {}) or {}).get(profile) or {}
    if getattr(platform, "value", str(platform)).lower() in _platform_names(own_adapters):
        return None
    metadata = sub.get("delivery_metadata") or {}
    guild = metadata.get("scope_id") or metadata.get("guild_id")
    parent = metadata.get("parent_chat_id")
    chat, thread = sub.get("chat_id"), sub.get("thread_id") or None
    user_id = sub.get("user_id") or None
    chat_type = _chat_type_of(sub, metadata)
    thread_like = bool(thread) or chat_type in _THREAD_CHAT_TYPES
    # The anchor a channel route may stand in for. Only a KNOWN non-thread ``chat_type`` proves
    # ``chat`` is the conversation a thread lives in: a DM or a channel carries its own parent, so
    # only a route that really names that chat may claim it — standing the ROUTE's chat in instead
    # let any channel route on the platform match itself and refuse a DM thread the default profile
    # owns (#151520). Known means supplied by the subscriber (``add_notify_sub`` copies it into the
    # metadata): the row column defaults to 'dm' when none was given, so a CLI Discord thread row
    # storing the thread's own id in ``chat_id`` would read as hosted. Such a row, and an untyped
    # legacy one, has no knowable parent and the ordered gate keeps its historical assumption: an
    # earlier channel route is never skipped (#110919).
    stated_type = str(metadata.get("chat_type") or "").strip().lower()
    hosted_parent = chat if thread_like and stated_type and stated_type not in _THREAD_CHAT_TYPES else None
    # Preserve canonical route order, including equal-specificity ties. An older
    # row missing an anchor must not skip a potentially winning route. Reuse the
    # route's matcher (including platform-specific identity aliases), not a second
    # hand-maintained equality implementation.
    for route in getattr(config, "profile_routes", None) or []:
        if route.matches(platform.value, guild_id=guild, chat_id=chat,
                         thread_id=thread, parent_chat_id=parent, user_id=user_id):
            if route.profile != profile:
                _warn_unroutable_sub_once(
                    sub, platform,
                    "kanban notifier: subscription for %s on %s chat %s is stamped with profile %s but a "
                    "profile_routes entry pins that chat to profile %s; it will not be delivered. "
                    "Re-subscribe with `hermes kanban notify-subscribe ... --notifier-profile %s`.",
                    profile, route.profile, route.profile)
                return None
            from gateway.run import _multiplex_profile_homes
            served = {name for name, _home in _multiplex_profile_homes(config)}
            return primary if profile in served else None
        if route.matches(platform.value, guild_id=guild or route.guild_id, chat_id=chat,
                         thread_id=thread,
                         parent_chat_id=parent or hosted_parent or (route.chat_id if thread_like else None),
                         user_id=user_id or route.user_id):
            return None
    # A stateless (api_server) subscription carries a RAW session id, not a routable chat, so no
    # profile_routes entry can anchor it — and a platform-wide api_server route would deny the
    # default profile's own api_server destinations. The shared listener mirrors /p/<profile>/ for
    # every served profile, so the owner's own session store is the proof: authorize exactly the
    # session that lives in the served profile's state.db, never the platform. The default profile
    # keeps the historical fallthrough below (no store read).
    if profile != primary_profile and getattr(platform, "value", platform) == "api_server" \
            and session_owned_by_profile(config, profile, chat):
        return primary
    return primary if profile == primary_profile else None


# --- Collection (runs in a worker thread) ---


class _Collector:
    """One tick's claim state: which profiles/platforms this gateway serves and the GC gate."""

    def __init__(self, runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool, gc_retention_days: int) -> None:
        self.runner = runner
        self.kb = kb
        self.notifier_profile = notifier_profile
        self.gc_due = gc_due
        self.gc_retention_days = gc_retention_days
        self.deliveries: list[dict] = []
        self.report = PassReport()
        self.include_unowned = runner._owns_kanban_dispatcher_lock()
        self.profile_adapters = getattr(runner, "_profile_adapters", {})
        self.notifier_profiles = {notifier_profile}
        self.notifier_profiles.update(str(p).strip() for p in self.profile_adapters if str(p).strip())
        config = getattr(runner, "config", None)
        if getattr(config, "multiplex_profiles", False):
            self.notifier_profiles.update(
                route.profile for route in config.profile_routes
                if route.enabled and route.platform in _platform_names(runner.adapters)
            )
        # Include every platform any secondary profile has live. This is only a
        # coarse pre-filter; exact destination authorization runs before claim
        # and again at delivery, rewinding if the route or adapter changed.
        self.active_platforms = _platform_names(runner.adapters).union(
            *(_platform_names(m) for m in self.profile_adapters.values()))
        # Legacy Desktop ``tui`` rows of chats this gateway's LOCAL route now owns (gateway/kanban_tui_owner.py):
        # only the ones the legacy backend must refuse are claimed; the rest stay with it. [daveey]
        from gateway.kanban_tui_owner import TUI
        self.claim_platforms = (self.active_platforms | {TUI}
                                if "local" in _platform_names(runner.adapters) else self.active_platforms)
        self.serving_key = _serving_key(runner, self)

    def collect(self) -> list[dict]:
        if not self.active_platforms:
            self.report.retry()
            logger.debug("kanban notifier: no connected adapters; skipping tick")
            return self.deliveries
        # Poll each resolved DB path once: several slugs can map to one DB when
        # HERMES_KANBAN_DB pins the board path. The whole tick resolves pin-first:
        # on a dispatcher-pinned box each enumerated slug must map to the pinned
        # DB, never to that slug's own (empty) physical file.
        kb = self.kb
        with _pin_first():
            seen_db_paths: set[str] = set()
            for board_meta in self._boards():
                slug = board_meta.get("slug") or kb.DEFAULT_BOARD
                db_path = board_meta.get("db_path")
                try:
                    resolved_db_path = str(Path(db_path).expanduser().resolve()) if db_path else str(kb.kanban_db_path(slug).resolve())
                except Exception:
                    self.report.retry()
                    resolved_db_path = f"slug:{slug}"
                if resolved_db_path in seen_db_paths:
                    logger.debug("kanban notifier: skipping duplicate board slug %s for DB %s", slug, resolved_db_path)
                    continue
                seen_db_paths.add(resolved_db_path)
                with _la.pass_(f"notifier.collect_board/{slug}") as acct:  # rows = deliveries claimed [daveey]
                    before = len(self.deliveries)
                    if self.collect_board(slug) is _SKIPPED:
                        acct.skip()
                    acct.rows(len(self.deliveries) - before)
        return self.deliveries

    def _boards(self) -> list:
        """Default-board fallback preserves delivery, not a complete census."""
        try:
            return self.kb.list_boards(include_archived=False)
        except Exception:  # health: allow BLE001 -- same fallback, with an explicit retry obligation
            self.report.retry()
            logger.debug("kanban notifier: board census failed", exc_info=True)
            return [self.kb.read_board_metadata(self.kb.DEFAULT_BOARD)]

    def _probe_board(self, slug: str) -> tuple[bool, int, Optional[tuple]]:
        """``(has owned subs, in-flight rows, gate key)`` from one cheap read-only probe before the writable
        connect() (schema init, WAL sidecars, checkpoints). A probe failure falls back to the writable open with
        no key, so the pass runs."""
        try:
            count, inflight, key = _kbn().notify_gate_probe(
                board=slug, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned)
        # unreadable DB / bad slug / Path.resolve symlink loop (RuntimeError before 3.13): the writable open decides
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            logger.debug("kanban notifier: read-only subscription probe failed "
                         "for board %s (%s); falling back to writable open", slug, exc)
            return True, 0, None
        if count == 0:
            logger.debug("kanban notifier: board %s has no subscriptions owned by %s; skipping open",
                         slug, sorted(self.notifier_profiles))
        return count != 0, inflight, key

    def _gc_stale_subs(self, conn: Any, slug: str) -> None:
        """Best-effort stale-sub sweep: a failed sweep never blocks delivery; the next hourly gate retries."""
        try:
            _purged = _kbn().purge_stale_done_notify_subs(conn, max_age_days=self.gc_retention_days)
            if _purged:
                logger.info("kanban notifier: purged %d stale done/blocked-task subscription(s) on board %s (retention %dd)",
                            _purged, slug, self.gc_retention_days)
        except Exception as _gc_exc:
            logger.debug("kanban notifier: stale-sub GC failed for board %s: %s", slug, _gc_exc)

    def _claim_for_sub(self, conn: Any, slug: str, sub: dict) -> Optional[dict]:
        """Claim one subscription's unseen events; None when skipped or nothing new."""
        owner_profile = sub.get("notifier_profile") or None
        platform = (sub.get("platform") or "").lower()
        from gateway import kanban_tui_owner
        if platform == kanban_tui_owner.TUI and platform in self.claim_platforms:
            return kanban_tui_owner.claim(self, conn, slug, sub)
        if platform not in self.active_platforms:
            logger.debug("kanban notifier: subscription for %s on %s skipped; adapter not connected",
                         sub.get("task_id"), platform or "<missing>")
            return None
        from gateway.config import Platform
        if _adapter_for_subscription(self.runner, Platform(platform), sub, owner_profile or self.notifier_profile) is None:
            _warn_anchorless_thread_sub_once(sub, platform)
            return None
        old_cursor, cursor, events = _kbn().claim_unseen_events_for_sub(
            conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
            thread_id=sub.get("thread_id") or "", kinds=TERMINAL_KINDS, durable=True,
        )
        if not events:
            return None
        events = coalesce_superseded_blocks(events)  # cursor range stays whole; only the render is coalesced
        task = self.kb.get_task(conn, sub["task_id"])
        logger.debug("kanban notifier: claimed %d event(s) for %s on board %s cursor %s→%s",
                     len(events), sub["task_id"], slug, old_cursor, cursor)
        from gateway.kanban_wake_sibling import tui_sibling_floor
        sub = kanban_tui_owner.with_tip_chats(self, conn, sub)  # its tui rows sit on the chat's compression tips
        tui_floor = tui_sibling_floor(conn, sub)
        return {"sub": sub, "old_cursor": old_cursor, "cursor": cursor, "events": events, "task": task, "board": slug,
                "tui_notice": tui_floor is not None, "tui_floor": tui_floor}

    def collect_board(self, slug: str) -> Any:
        """Claim events on one board, appending delivery dicts to ``deliveries``. Returns :data:`_SKIPPED` when
        the board's gate key proves the pass would claim, recover and sweep nothing (:func:`_gate_skips`)."""
        has_subs, inflight, board_key = self._probe_board(slug)
        if inflight or board_key is None:
            self.report.retry()
        gate = _gate_state(self.runner)
        if not has_subs:
            gate.pop(slug, None)
            return None
        key = None if board_key is None else (board_key, self.serving_key)
        now = time.monotonic()
        if _gate_skips(gate.get(slug), key, inflight=inflight, gc_due=self.gc_due, now=now):
            return _SKIPPED
        gate.pop(slug, None)
        try:
            conn = _kbc().connect(board=slug)
        except Exception as exc:
            logger.debug("kanban notifier: cannot open board %s: %s", slug, exc)
            self.report.retry()
            return None
        try:
            if self.gc_due:
                self._gc_stale_subs(conn, slug)
            # A claim whose holder died between claim and send is rewound before this tick claims again.
            # Messaging has no transcript row to dedupe against, so a crash after a successful send and before
            # the ack can deliver twice; that is the at-least-once trade the tui path already makes. [daveey]
            try:
                _kbn().recover_orphaned_notify_claims(conn)
            except Exception:  # health: allow BLE001 -- retain the existing recovery retry after a swallowed failure
                self.report.retry()
                logger.debug("kanban notifier: claim recovery failed for %s", slug, exc_info=True)
            # No explicit init_db(): connect() already runs the migration once per
            # process, and init_db() would re-run it on a second connection racing
            # the first.
            subs = _kbn().list_notify_subs(
                conn, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned,
                platforms=self.claim_platforms, pending_only=True, pending_kinds=self._pending_kinds(),
            )
            if subs:
                # Claims, refused routes and successful sends all require a later
                # structural settlement check; an empty delivery list is not proof.
                self.report.retry()
            if not subs:
                logger.debug("kanban notifier: board %s has no subscriptions", slug)
                # Nothing pending, in flight or unclaimed: the next pass is due only when the key moves (C10: a
                # pass that left a pending sub unclaimed, for want of an adapter, an anchor or a TUI owner, is
                # never recorded, so the next tick runs it again).
                if key is not None and inflight == 0:
                    gate[slug] = (key, now)
            for sub in subs:
                try:
                    claimed = self._claim_for_sub(conn, slug, sub)
                    if claimed is not None:
                        self.deliveries.append(claimed)
                except Exception as sub_exc:
                    # One bad subscription must not block the rest of the tick.
                    logger.warning("kanban notifier: subscription for %s on board %s failed: %s",
                                   sub.get("task_id"), slug, sub_exc)
        finally:
            conn.close()
        return None

    def _pending_kinds(self) -> dict:
        """The kinds each listed row's claim reads (:func:`list_notify_subs` ``pending_kinds``): a row whose only
        unseen events are kinds its claim never takes would be listed every tick to claim nothing."""
        from gateway import kanban_tui_owner
        kinds = {"": TERMINAL_KINDS}
        if kanban_tui_owner.TUI in self.claim_platforms:
            kinds[kanban_tui_owner.TUI] = tuple(kanban_tui_owner.notify_kinds())
        return kinds


# --- Per-board skip gate (card H1, t_01a1d563324d7e8e design §3 / review R4, C10) [daveey] ---
# A board's pass is skipped only when its key matches the key read before the last FULL pass, that pass listed no
# pending subscription (so it left nothing unclaimed), and nothing is due: no in-flight claim on the board (orphan
# and stale-claim recovery are due on time, NOTIFY_CLAIM_STALE_S, not on a write), no hourly GC, and the last full
# pass is younger than _GATE_FLOOR_S. The key is the board's activity revision, a digest of the subscription
# bookkeeping columns the revision ignores (kanban_db_notify.notify_gate_probe), and what this gateway serves
# (_serving_key): an adapter (re)connecting or a route appearing re-runs every board.
_SKIPPED = object()
_GATE_FLOOR_S = 60.0


def _gate_state(runner: Any) -> dict:
    """slug -> ``(key, monotonic time of the full pass it was read before)``, kept on the runner across ticks."""
    state = getattr(runner, "_kanban_notifier_gate", None)
    if state is None:
        state = {}
        with contextlib.suppress(Exception):
            runner._kanban_notifier_gate = state
    return state


def _gate_skips(recorded: Optional[tuple], key: Optional[tuple], *, inflight: int, gc_due: bool, now: float) -> bool:
    if recorded is None or key is None or inflight or gc_due:
        return False
    return recorded[0] == key and now - recorded[1] < _GATE_FLOOR_S


def _serving_key(runner: Any, collector: _Collector) -> tuple:
    """What decides which rows this gateway lists and can claim: the platforms and profiles it serves, the
    dispatcher-lock legacy-row ownership, each adapter object (a reconnect that swaps it re-runs) and the routes
    that anchor a subscription to a profile."""
    def adapters(mapping: Any) -> tuple:
        return tuple(sorted((getattr(p, "value", str(p)).lower(), id(a)) for p, a in (mapping or {}).items()))
    config = getattr(runner, "config", None)
    profile_adapters = getattr(runner, "_profile_adapters", {}) or {}
    return (
        tuple(sorted(collector.active_platforms)), tuple(sorted(collector.claim_platforms)),
        tuple(sorted(str(p) for p in collector.notifier_profiles)), bool(collector.include_unowned),
        adapters(getattr(runner, "adapters", None)),
        tuple(sorted((str(name), adapters(m)) for name, m in profile_adapters.items())),
        bool(getattr(config, "multiplex_profiles", False)),
        tuple(repr(route) for route in (getattr(config, "profile_routes", None) or [])),
    )


@_la.accounted("notifier.collect", rows=True)
def _notifier_collect(runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool,
                      gc_retention_days: int, report: Optional[PassReport] = None) -> list[dict]:
    """Claim unseen terminal events for every owned subscription on every board.

    Each gateway polls only subscriptions owned by profiles whose adapters it
    hosts; legacy rows without a profile stamp are visible only to the process
    holding the singleton dispatcher lock.
    """
    collector = _Collector(
        runner, kb, notifier_profile=notifier_profile, gc_due=gc_due, gc_retention_days=gc_retention_days,
    )
    if report is not None:
        collector.report = report
    return collector.collect()


# --- Per-event message formatting: kind -> (msg, wake_handoff, wake_review_detail) ---
# ``None`` for handoff / review_detail leaves the accumulated wake value untouched.


def _payload(ev: Any, key: str) -> Any:
    """Shared "payload present and truthy" read."""
    return ev.payload.get(key) if ev.payload and ev.payload.get(key) else None


def _clip(ev: Any, key: str, msg_key: str, limit: int) -> str:
    """Catalog message ``msg_key`` (``{value}`` placeholder) rendered with the truncated payload
    value, or ``""`` when absent."""
    value = _payload(ev, key)
    return t(msg_key, value=str(value)[:limit]) if value else ""


_NL = "\n{}"


def _first_line(text: str, limit: int) -> str:
    lines = text.strip().splitlines()
    return lines[0][:limit] if lines else text[:limit]


def _fmt_completed(ev, n) -> tuple:
    # Prefer the run summary from the event payload; fall back to task.result for legacy rows.
    wake_handoff = None
    payload_summary = _payload(ev, "summary")
    if payload_summary:
        wake_handoff = _first_line(str(payload_summary), 200)
    elif n.task and n.task.result:
        from hermes_cli.kanban_final_send import public_summary
        wake_handoff = _first_line(public_summary(n.task.result), 160)
    from hermes_cli.kanban_pr_landing import left_open_notice
    if disposition := left_open_notice(ev.payload):
        wake_handoff = f"{wake_handoff}\n{disposition}" if wake_handoff else disposition
    from hermes_cli.kanban_artifact_receipt import format_receipt
    if custody := format_receipt(ev.payload):
        wake_handoff = (wake_handoff or "") + custody
    handoff = f"\n{wake_handoff}" if wake_handoff is not None else ""
    return t("gateway.kanban.ping.completed", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_review_requested(ev, n) -> tuple:
    # Implementation done; task moved to the review lane. Carry the handoff
    # into the wake turn like ``completed`` so the reviewer needn't re-read the board.
    handoff = ""
    wake_handoff = None
    summary = _payload(ev, "summary")
    if summary:
        summary = str(summary)
        handoff = f"\n{summary[:200]}"
        wake_handoff = _first_line(summary, 200)
    return t("gateway.kanban.ping.review_requested", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_changes_requested(ev, n) -> tuple:
    payload = ev.payload or {}
    reason = _safe_review_reason(payload.get("reason"))
    reviewer = _safe_review_reason(payload.get("reviewer"), 48)
    implementer = _safe_review_reason(payload.get("implementer"), 48)
    reason_text = reason or t("gateway.kanban.ping.changes_default_reason")
    provenance = t("gateway.kanban.ping.reviewer_suffix", reviewer=reviewer) if reviewer else ""
    if implementer:
        provenance += t("gateway.kanban.ping.implementer_suffix", implementer=implementer)
    msg = t("gateway.kanban.ping.changes_requested",
            board_tag=n.board_tag, task_id=n.task_id, reason=reason_text, provenance=provenance)
    return msg, None, reason_text


def _fmt_block_loop_detected(ev, n) -> tuple:
    """Re-blocked for the same cause past the limit and routed to `triage`.

    It emits no blocked/status event, so ping loudly here. A repeated-block
    circuit breaker establishes that orchestration attention is needed; it
    does NOT establish that a human decision or owner input exists. Use
    neutral orchestration wording unless the block was typed as a genuine
    owner-input request (`needs_input`, the only kind that carries a concrete
    question for the owner).
    """
    kind = _payload(ev, "kind")
    decision = kind == "needs_input"
    msg = t(
        "gateway.kanban.ping.triage", head=n.head,
        why=t("gateway.kanban.ping.triage_decision" if decision else "gateway.kanban.ping.triage_attention"),
        recurrences=_clip(ev, "recurrences", "gateway.kanban.ping.triage_recurrences", 200),
        reason=_clip(ev, "reason", "gateway.kanban.ping.reason_suffix", 160),
    )
    return msg, None, None


def _own_ask_amend(ev, chat_id) -> bool:
    """A metadata-only ask amendment made by the subscriber chat itself."""
    from hermes_cli.kanban_block_notice import actor_is_chat, is_metadata_only
    return ev.kind == "blocked" and is_metadata_only(ev.payload) and actor_is_chat(ev.payload.get("actor"), chat_id)


def _fmt_blocked(ev, n) -> tuple:
    from hermes_cli.kanban_block_notice import ask_update_notice, block_notice, is_metadata_only
    if is_metadata_only(ev.payload):
        # An ask amendment on a card already parked, not a new block. [daveey]
        chat_id = (getattr(n, "sub", None) or {}).get("chat_id")
        body = ask_update_notice(n.task, n.task_id, n.board_slug, ev.payload, chat_id=chat_id)
        return (f"⏸ {n.head} {body}", body, None) if body is not None else (None, None, None)
    body = block_notice(n.task, n.task_id, n.board_slug, reason=str(_payload(ev, "reason") or ""), actor=str(_payload(ev, "actor") or ""))
    return f"⏸ {n.head} {body}", body, None


def _fmt_failure(kind: str):
    """gave_up / crashed notice via the shared classifier: real cause, recorded retry state, no
    unsupported promises. [daveey]"""
    def fmt(ev, n) -> tuple:
        from hermes_cli.kanban_failure_summary import describe_failure
        body = describe_failure(kind, n.title, ev.payload or {})
        return f"✖ {n.head}{body}\nLogs: `hermes kanban log {n.task_id}`.", None, None
    return fmt


def _fmt_quota_episode(ev, n) -> tuple:
    from hermes_cli.kanban_quota_episode import notice_text
    return f"⏳ {n.head}{notice_text(ev.payload)}", None, None


def _fmt_repin_notice(ev, n) -> tuple:
    from hermes_cli.kanban_repin_notice import notice_text
    return f"⚠ {n.head}: {notice_text(ev.payload)}", None, None


def _fmt_unproven_notice(ev, n) -> tuple:
    from hermes_cli.kanban_wake_unproven import notice_text
    return f"⚠ {n.head}: {notice_text(ev.payload)}", None, None


def _fmt_parent_held(ev, n) -> tuple:
    from hermes_cli.kanban_parent_held import text
    body = text(ev.payload or {})
    return f"⏸ {n.head}: {body}", body, None


def _fmt_parent_unclaimed(ev, n) -> tuple:
    from hermes_cli.kanban_parent_unclaimed import notice_text
    return f"⏳ {n.head}: {notice_text(ev.payload)}", None, None


def _fmt_park_progress(ev, n) -> tuple:
    from hermes_cli.kanban_done_tail import notice_text
    body = notice_text(ev.payload)
    return f"ℹ {n.head}: {body}", body, None


def _fmt_decision_requested(ev, n) -> tuple:
    from hermes_cli.kanban_decision_ask import notice_text
    body = notice_text(ev.payload)
    return f"\u2753 {n.head}: {body}", body, None


def _fmt_chat_wait(ev, n) -> tuple:
    from hermes_cli.kanban_chat_wait import notice_text
    return f"⏳ {n.head}: {notice_text(ev.payload)}", None, None


def _fmt_timed_out(ev, n) -> tuple:
    limit = int(_payload(ev, "limit_seconds") or 0)
    minutes = max(1, round(limit / 60)) if limit else 0
    span = t("gateway.kanban.ping.limit_minutes", minutes=minutes) if minutes else t("gateway.kanban.ping.limit_generic")
    from hermes_cli.kanban_failure_summary import retry_promised
    if not retry_promised(ev.payload or {}):
        # The localized notice promises an automatic retry; only the recorded retry policy may.
        return f"⏱ {n.head} ran past {span} and was stopped; retry state was not recorded.", None, None
    return t("gateway.kanban.ping.timed_out", head=n.head, span=span), None, None


def _fmt_resolved_check_drop(ev, n) -> tuple:
    """The ask's probe was dropped (resolved_check_broken/_lost): the block notice plus the loss of automatic
    detection, delivered once per drop event through the subscription cursor. [daveey]"""
    from hermes_cli.kanban_block_notice import block_notice
    body = block_notice(n.task, n.task_id, n.board_slug, reason=str(_payload(ev, "reason") or ""), drop_event=ev.kind)
    return f"⏸ {n.head} {body}", body, None


def _fmt_spend_budget(ev, n):
    from hermes_cli.kanban_spend_decision import notice
    body = notice({**(ev.payload or {}), "task_id": getattr(n, "task_id", None)})
    return f"⏸ {n.head} {body}", body, None


def _fmt_request_withdrawn(ev, n):
    detail = ("the card was archived. No answer is needed for this request; "
              "this is not approval and not proof of completion.")
    return f"ℹ {n.head} request withdrawn: {detail}", f"Request withdrawn: {detail}", None


# archived / unblocked are claimed (so the cursor advances past them) but
# intentionally silent (no formatter), and excluded from _WAKE_KINDS so they
# never wake the creator.
_EVENT_FORMATTERS: dict[str, Callable[[Any, _KanbanNotification], tuple]] = {
    "park_progress_notice": _fmt_park_progress,
    "decision_requested": _fmt_decision_requested,
    "request_withdrawn": _fmt_request_withdrawn,
    "resolved_check_broken": _fmt_resolved_check_drop,
    "resolved_check_lost": _fmt_resolved_check_drop,
    "completed": _fmt_completed,
    "blocked": _fmt_blocked,
    "failure_finalized": _fmt_failure("failure_finalized"),
    "gave_up": _fmt_failure("gave_up"),
    "crashed": _fmt_failure("crashed"),
    "timed_out": _fmt_timed_out,
    "status": lambda ev, n: (t("gateway.kanban.ping.status", head=n.head, status=_payload(ev, "status") or ""), None, None),
    "review_requested": _fmt_review_requested,
    "changes_requested": _fmt_changes_requested,
    "block_loop_detected": _fmt_block_loop_detected,
    "quota_episode_notice": _fmt_quota_episode,
    "worker_repin_notice": _fmt_repin_notice,
    "wake_probe_unproven_notice": _fmt_unproven_notice,
    "parent_held": _fmt_parent_held,
    "dependency_parent_unclaimed": _fmt_parent_unclaimed,
    "spend_budget_decision_ready": _fmt_spend_budget,
    "chat_wait_unclaimed": _fmt_chat_wait,
}


# --- Delivery of one claimed batch (one subscription, N events) ---


class _KanbanNotification:
    """Deliver one subscription's claimed events, then settle the cursor.

    Both legs of notify+wake must succeed before settling. Sent pings have a
    separate durable checkpoint so wake retries do not resend them. Admission
    is at-least-once queueing, not an execution or final-response receipt.
    """

    def __init__(self, runner: Any, d: dict, *, platform_cls: Any, sub_fail_counts: dict) -> None:
        self.runner = runner
        self.d = d
        self.platform_cls = platform_cls
        self.sub_fail_counts = sub_fail_counts
        self.sub = sub = d["sub"]
        # The chat that amended an ask metadata-only already knows it: no ping and no wake for it,
        # while the claimed cursor still passes the event. [daveey]
        if any(_own_ask_amend(ev, sub.get("chat_id")) for ev in d["events"]):
            self.d = d = {**d, "events": [ev for ev in d["events"] if not _own_ask_amend(ev, sub.get("chat_id"))]}
        self.task = task = d["task"]
        self.board_slug = d.get("board")
        self.platform_str = (sub["platform"] or "").lower()
        self.task_id = sub["task_id"]
        self.sub_profile = sub.get("notifier_profile") or ""
        self.title = (task.title if task else sub["task_id"])[:120]
        self.board_tag = t("gateway.kanban.ping.board_tag", board=self.board_slug) if self.board_slug else ""
        # Attribute the ping to the worker that did the work.
        tag = t("gateway.kanban.ping.assignee_tag", assignee=task.assignee) if task and task.assignee else ""
        self.head = t("gateway.kanban.ping.head", board_tag=self.board_tag, assignee_tag=tag, task_id=self.task_id)
        # The wake self-post path needs the key even when every event was skipped.
        self.sub_key = (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")
        mode = sub.get("delivery_mode") or "notify"
        self.wake_agent = mode in ("notify+wake", "wake")
        self.send_passive = mode != "wake"
        # Worker handoff carried into the synthetic wake turn so the woken
        # creator doesn't re-decompose work already on the board.
        self.wake_handoff = self.wake_review_detail = self.session_key = self.synth = ""
        self.plat: Any = None
        self.adapter: Any = None
        self.is_push_adapter = True
        self.wake_kinds: set = set()
        self.wake_card: Optional[dict] = None

    # -- cursor / subscription ops (blocking, run in a fresh-context thread) --

    async def rewind(self) -> None:
        await _to_thread_process_service(
            self.runner._kanban_rewind, self.sub, self.d["cursor"], self.d.get("old_cursor", 0), self.board_slug,
        )

    async def advance(self) -> None:
        await _to_thread_process_service(self.runner._kanban_advance, self.sub, self.d["cursor"], self.board_slug)

    async def unsub(self) -> None:
        await _to_thread_process_service(self.runner._kanban_unsub, self.sub, self.board_slug)

    def clear_failures(self) -> None:
        self.sub_fail_counts.pop(self.sub_key, None)

    async def delivery_failed(self, fmt: str, prefix: tuple, drop_fmt: str, exc: Exception, exc_info: bool) -> None:
        """Bump the failure counter; drop the sub past the limit, else rewind the claim so the next tick retries."""
        fails = self.sub_fail_counts.get(self.sub_key, 0) + 1
        self.sub_fail_counts[self.sub_key] = fails
        logger.warning(fmt, *prefix, fails, MAX_SEND_FAILURES, exc, exc_info=exc_info)
        # Withdrawal is a durable revocation receipt, not a disposable ping.
        has_withdrawal = any(ev.kind == "request_withdrawn" for ev in self.d["events"])
        if fails >= MAX_SEND_FAILURES and not has_withdrawal:
            logger.warning(drop_fmt, self.task_id, self.platform_str, fails)
            await _to_thread_process_service(
                self.runner._kanban_drop_failed, self.sub, self.d.get("old_cursor", 0), self.board_slug,
            )
            self.clear_failures()
        # A withdrawal may have committed while an older batch was being sent.
        # The transactional drop guard retains it; rewind that older claim.
        await self.rewind()

    async def _wake_failed(self, fmt: str, exc: Exception) -> None:
        drop_fmt = "kanban notifier: dropping subscription %s on %s after %d consecutive wake failures"
        await self.delivery_failed(fmt, (self.task_id,), drop_fmt, exc, True)

    # -- formatting --

    def format_event(self, ev: Any) -> Optional[str]:
        """Render one event; accumulates wake handoff/review detail. None → silent kind."""
        from hermes_cli.kanban_failure_notice import provisional_failure
        if provisional_failure(ev):
            return None
        formatter = _EVENT_FORMATTERS.get(ev.kind)
        if formatter is None:
            return None
        msg, handoff, review_detail = formatter(ev, self)
        if handoff is not None:
            self.wake_handoff = handoff
        if review_detail is not None:
            self.wake_review_detail = review_detail
        return msg

    def build_wake_text(self) -> None:
        """Set ``wake_kinds`` / ``session_key`` / ``synth`` for the wake paths."""
        task, sub = self.task, self.sub
        from hermes_cli.kanban_failure_notice import provisional_failure
        self.wake_kinds = {ev.kind for ev in self.d["events"] if ev.kind in _WAKE_KINDS
                           and not provisional_failure(ev)} if self.wake_agent else set()
        self.wake_diagnostic = all(diagnostic_event(ev) for ev in self.d["events"] if ev.kind in self.wake_kinds)
        if not self.wake_kinds:
            return
        if self.is_push_adapter:
            self.session_key = getattr(task, "session_id", None) or ""
        else:
            # Non-push wakes target sub["chat_id"] (the raw session id the
            # subscriber registered). task.session_id may be a WORKER session
            # for child tasks; use it only for legacy rows.
            self.session_key = sub["chat_id"] or getattr(task, "session_id", None) or ""
        # i18n keys: gateway.kanban.wake.<kind> for each _WAKE_KINDS entry.
        from hermes_cli.kanban_spend_decision import NOTICE as _SPEND, wake_status
        _parts = [wake_status([ev.payload for ev in self.d["events"] if ev.kind == _SPEND]) if k == _SPEND
                  else t(f"gateway.kanban.wake.{k}") for k in _WAKE_KINDS
                  if k in self.wake_kinds and k != "failure_finalized"]
        from hermes_cli.kanban_failure_summary import describe_failure
        _parts.extend(describe_failure(ev.kind, self.title, ev.payload or {})
                      for ev in self.d["events"] if ev.kind == "failure_finalized")
        _status = t("gateway.kanban.wake.status_joiner").join(_parts) or t("gateway.kanban.wake.status_default")
        synth = t(
            "gateway.kanban.wake.message",
            task_id=sub["task_id"], status=_status, title=self.title,
            assignee=task.assignee if task else "", board=self.board_slug,
        )
        # Label as an automatic notification and carry the handoff so the
        # creator inspects the board instead of re-decomposing.
        if self.wake_handoff:
            synth += "\n" + t("gateway.kanban.wake.handoff", summary=self.wake_handoff)
        if self.wake_review_detail:
            synth += "\n" + t("gateway.kanban.wake.review_detail", reason=self.wake_review_detail)
        lines = []
        if self.d.get("tui_notice"):
            # The chat's tui row stays silent for these events (kanban_wake_sibling): this turn shows its notice.
            from gateway.kanban_wake_sibling import notice_lines
            if lines := notice_lines(sub, task, self.d["events"], self.board_slug, self.d.get("tui_floor")):
                synth += "\n" + "\n".join(lines)
        self.synth = synth + "\n\n" + t("gateway.kanban.wake.guidance")
        # What a later wake for the same chat folds from while this one still waits (kanban_wake_fold). The
        # notices survive a fold that replaces this card: the tui row was settled past them.
        self.wake_card = {"task_id": sub["task_id"], "board": self.board_slug or "",
                          "kinds": [k for k in _WAKE_KINDS if k in self.wake_kinds], "text": synth}
        if lines:
            self.wake_card["notices"] = list(lines)

    def _log_woke(self) -> None:
        logger.info("kanban notifier: woke agent for %s on %s/%s profile=%s events=%s",
                    self.task_id, self.platform_str, self.sub["chat_id"], self.sub_profile or "default", self.wake_kinds)

    def _served_wake_profile(self) -> Optional[str]:
        """The subscription's profile when THIS gateway is a multiplexer serving it, else ``None``.

        ``None`` keeps the historical path: a standalone ``hermes -p <name>`` gateway owns its own
        listener and key, so its api_server wakes keep using the HTTP self-post.
        """
        if not self.sub_profile:
            return None
        if not getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
            return None
        return self.sub_profile

    def _owner_scope(self):
        """Runtime scope of the subscription's profile under multiplex, else a no-op context."""
        runner = self.runner
        served_profile = self._served_wake_profile()
        if not served_profile:
            return contextlib.nullcontext()
        from gateway.run import _async_profile_runtime_scope
        from gateway.session import SessionSource
        source = SessionSource(platform=self.plat, chat_id=self.sub["chat_id"], profile=served_profile)
        return _async_profile_runtime_scope(runner._resolve_profile_home_for_source(source))

    def _try_interactive_sideband_wake(self) -> bool:
        """Route interactive desktop/TUI/local Kanban wakes into ``session_events`` instead of ``role='user'``."""
        try:
            from tui_gateway.kanban_unloaded import find_session_db

            candidates = [self.session_key, self.sub.get("chat_id") or ""]
            for cid in candidates:
                if not cid:
                    continue
                with find_session_db(cid) as (db, tip):
                    target = tip or cid
                    if db is None or not getattr(db, "should_route_notice_to_sideband", lambda _id: False)(target):
                        continue
                    keys = [f"{self.board_slug}:{int(ev.id)}" for ev in (self.d.get("events") or ())
                            if getattr(ev, "id", None) is not None]
                    meta: dict[str, Any] = {
                        "display_text": self.synth,
                        "task_id": self.task_id,
                        "board": self.board_slug,
                    }
                    if keys:
                        meta["kanban_event_keys"] = keys
                    if self.wake_diagnostic:
                        meta["notification_category"] = "diagnostic"
                    db.append_session_event(target, "kanban_notice", self.synth, meta)
                    return True
        except (OSError, RuntimeError, ValueError, TypeError):
            logger.debug("kanban notifier sideband lookup failed for %s", self.task_id, exc_info=True)
        return False

    async def wake(self) -> None:
        """Wake the creator session (raises on failure): push adapters get a full SessionSource, non-push a raw self-post."""
        from gateway.wake import deliver_wake
        sub = self.sub
        if not self.is_push_adapter:
            if await asyncio.to_thread(self._try_interactive_sideband_wake):
                self._log_woke()
                return
            # A served profile's raw-session wake runs in THAT profile's scope, in-process: the
            # shared listener's /p/<profile>/ self-post would need the profile's own
            # API_SERVER_KEY, which a route-only profile legitimately does not have, and an
            # unprefixed self-post would resume the session in the DEFAULT profile's store.
            async with self._owner_scope():
                await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key,
                                   core_update_notifier=True,
                                   profile=self._served_wake_profile(),
                                   notification_category="diagnostic" if self.wake_diagnostic else "result")
            self._log_woke()
            return
        from gateway.session import SessionSource
        # Rebuild the creator's real session scope from the persisted chat_type:
        # build_session_key() keys DMs differently from group/thread, so a
        # hardcoded "group" mis-routed DM/thread creators into a fresh session.
        # Legacy rows may carry chat_type in delivery_metadata; last resort is
        # "group". A mismatch only degrades to a fresh session.
        # Legacy rows written before the column existed may still carry chat_type in delivery_metadata
        # (#60600 rows) — fall back to that, then to "group" (the historical default that suits the
        # dashboard/group flows). handle_message() get_or_create_session's the target, so a mismatch only
        # ever degrades to a fresh session, never an exception.
        _delivery_meta = sub.get("delivery_metadata") or {}
        _chat_type = str(sub.get("chat_type") or _delivery_meta.get("chat_type") or "").strip()
        _source = SessionSource(
            platform=self.plat, chat_id=sub["chat_id"], chat_type=_chat_type or "group",
            thread_id=sub.get("thread_id") or None, user_id=sub.get("user_id"), user_id_alt=sub.get("user_id_alt"),
            profile=self.sub_profile or None, scope_id=_wake_scope_id(self.adapter, sub),
            parent_chat_id=_delivery_meta.get("parent_chat_id"),
        )
        _source._transport_adapter_ref = weakref.ref(self.adapter)
        from gateway.run import _async_profile_runtime_scope
        if self.sub_profile and getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
            from hermes_cli.profiles import profile_exists
            if not profile_exists(self.sub_profile):
                raise RuntimeError(f"Kanban wake profile {self.sub_profile!r} no longer exists")
        async with _async_profile_runtime_scope(self.runner._resolve_profile_home_for_source(_source)):
            await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key, source=_source,
                               core_update_notifier=True,
                               notification_category="diagnostic" if self.wake_diagnostic else "result",
                               kanban_card=self.wake_card)
        self._log_woke()

    async def _send_event(self, ev: Any, msg: str) -> bool:
        """Send one text ping; raises on adapter exception or SendResult(success=False)."""
        from gateway.warning_notifications import present_notification
        sub, adapter = self.sub, self.adapter
        delivery_metadata = sub.get("delivery_metadata")
        metadata: dict[str, Any] = dict(delivery_metadata) if isinstance(delivery_metadata, dict) else {}
        if sub.get("thread_id") and not metadata.get("thread_id"):
            metadata["thread_id"] = sub["thread_id"]
        _send_res = None
        async def send_ping():
            nonlocal _send_res
            _send_res = await adapter.send(sub["chat_id"], msg, metadata=metadata)
        if not await present_notification(send_ping, platform=self.platform_str, diagnostic=diagnostic_event(ev)):
            return False
        # SendResult(success=False) without an exception is a FAILED delivery
        # (else the event is lost); None / non-SendResult keeps the
        # "no exception == delivered" contract.
        if getattr(_send_res, "success", True) is False:
            raise RuntimeError(f"adapter send() reported failure: {getattr(_send_res, 'error', None) or 'unknown error'}")
        logger.debug("kanban notifier: delivered %s event for %s to %s/%s on board %s",
                     ev.kind, self.task_id, self.platform_str, sub["chat_id"], self.board_slug)
        # Upload artifact paths from the handoff payload / legacy result as
        # native files. Both handoff kinds stage files for exactly this: a
        # review-bound card's files exist precisely so the human sees them at
        # handoff time. Retry exposure matches ``completed`` (the sub cursor is
        # rewound only when a send failed).
        if ev.kind in ("completed", "review_requested"):
            try:
                await self.runner._deliver_kanban_artifacts(
                    adapter=adapter, chat_id=sub["chat_id"], metadata=metadata,
                    event_payload=getattr(ev, "payload", None), task=self.task, board=self.board_slug,
                )
            except Exception as art_exc:
                logger.debug("kanban notifier: artifact delivery for %s failed: %s", self.task_id, art_exc)
        return True

    async def _settle_tui_sibling(self) -> None:
        """Record this wake on the chat's tui row too (kanban_wake_sibling.settle_tui_sibling); never fails delivery."""
        from gateway.kanban_wake_sibling import carried_ids, settle_tui_sibling
        carried = carried_ids(self.d["events"], self.d.get("tui_floor"))  # their lines rode this wake turn
        try:
            await _to_thread_process_service(partial(settle_tui_sibling, self.board_slug, self.sub,
                                                     int(self.d["cursor"]), carried))
        except Exception:  # health: allow BLE001 -- the wake is delivered; the tui row's claim-time check still covers it
            logger.warning("kanban notifier: settling the tui sibling of %s failed", self.task_id, exc_info=True)

    async def failure_receipts(self, lane, run_uids=()):
        return await _to_thread_process_service(partial(
            self.runner._kanban_sub_op, self.board_slug, "notify_failure_receipts", self.sub,
            lane=lane, run_uids=run_uids,
        ))

    async def _send_pings(self) -> bool:
        """Send every text ping; False when a send failed (claim already rewound/dropped)."""
        for ev in self.d["events"]:
            msg = self.format_event(ev)
            if msg is None:
                continue
            # Non-push adapters (api_server) always report SendResult(success=False)
            # from send(); treating that as failure would drop the sub forever and
            # make the wake path unreachable. Skip the doomed send; the self-post
            # IS the delivery and resolves the failure counter.
            if not self.is_push_adapter and self.wake_agent:
                logger.debug(
                    "kanban notifier: adapter %s has no push channel; skipping text ping for %s, relying "
                    "on wake self-post instead", self.platform_str, self.task_id,
                )
                continue
            if not self.send_passive:
                # Wake-only: the wake path is the sole delivery and resolves the counter.
                continue
            if ev.id <= self.sub.get("last_ping_event_id", 0):
                continue
            try:
                from hermes_cli.kanban_failure_notice import failure_uid
                uid = failure_uid(ev)
                if uid and uid in await self.failure_receipts("ping"):
                    continue
                if await self._send_event(ev, msg) is False:
                    continue
                if uid:
                    await self.failure_receipts("ping", [uid])
                await _to_thread_process_service(partial(
                    self.runner._kanban_sub_op, self.board_slug, "record_notify_ping", self.sub,
                    event_id=ev.id,
                ))
                self.clear_failures()
            except Exception as exc:
                await self.delivery_failed(
                    "kanban notifier: send failed for %s on %s (attempt %d/%d): %s", (self.task_id, self.platform_str),
                    "kanban notifier: dropping subscription %s on %s after %d consecutive send failures", exc, False,
                )
                return False
        return True

    async def deliver(self) -> None:
        if self.d.get("tui_owner"):
            if (self.d.get("events") or ()) and await asyncio.to_thread(self._try_interactive_sideband_wake):
                await self.advance()
                self.clear_failures()
                return
            # A legacy tui row this gateway claimed for its LOCAL route: FIFO wake or rewind, never
            # Platform("tui") (no such member: the ValueError branch below would advance past it). [daveey]
            from gateway.kanban_tui_owner import deliver as deliver_tui
            await deliver_tui(self)
            return
        try:
            self.plat = self.platform_cls(self.platform_str)
        except ValueError:
            await self.advance()
            return
        # Recheck the exact route after claiming: config/adapters can change between ticks. The
        # recheck reads the served profile's session store for a stateless destination, so it runs
        # off the event loop (the claim path already collects in a worker thread).
        adapter = await asyncio.to_thread(
            _adapter_for_subscription, self.runner, self.plat, self.sub, self.sub_profile or None)
        if adapter is None:
            logger.debug("kanban notifier: adapter %s disconnected before delivery for %s; rewinding claim",
                         self.platform_str, self.task_id)
            await self.rewind()
            return
        self.adapter = adapter
        from gateway.wake import adapter_supports_push
        self.is_push_adapter = adapter_supports_push(adapter)

        # Pings, artifact uploads (media policy) and the wake text (display.language) all read the
        # SUBSCRIBER profile's config; the notifier thread itself runs in the launch profile's scope.
        async with self._owner_scope():
            from gateway.session_notifier_drain import held_noted
            if self.wake_agent and held_noted():
                # Decide once before any delivery. Refusing a later chunk on a new
                # hold would rewind and replay earlier accepted chunks. An admitted
                # batch settles; the next tick waits with its cursor retained.
                await self.rewind()
                return
            if not await self._send_pings():
                return
            # All text pings delivered (or skipped for non-push / wake-only).
            original_events = self.d["events"]
            from hermes_cli.kanban_failure_notice import failure_uid, fresh_events
            wake_events = original_events
            if any(failure_uid(ev) for ev in original_events):
                wake_events = fresh_events(original_events, await self.failure_receipts("wake"))
            from gateway.warning_notifications import warning_notifications_enabled
            split = not warning_notifications_enabled(self.platform_str)
            wake_groups = ([wake_events] if not split else [
                [ev for ev in wake_events if diagnostic_event(ev)],
                [ev for ev in wake_events if not diagnostic_event(ev)],
            ])
            wake_payloads = []
            for events in wake_groups:
                if not events:
                    continue
                self.d = {**self.d, "events": events}
                self.wake_handoff = self.wake_review_detail = ""
                for ev in events:
                    self.format_event(ev)
                self.build_wake_text()
                if self.wake_kinds:
                    wake_payloads.append((self.synth, self.wake_diagnostic, self.wake_kinds,
                                          [failure_uid(ev) for ev in events if failure_uid(ev)]))
            self.d = {**self.d, "events": original_events}
        is_push = self.is_push_adapter
        from gateway.wake import WakeNotAccepted

        # A requested wake is required even when its passive ping already landed.
        if wake_payloads:
            try:
                for self.synth, self.wake_diagnostic, self.wake_kinds, run_uids in wake_payloads:
                    await self.wake()
                    if run_uids:
                        await self.failure_receipts("wake", run_uids)
                self.clear_failures()
            except WakeNotAccepted:
                # Startup / full queue is not a dead destination. Keep the durable
                # subscription alive regardless of how long admission takes.
                await self.rewind()
                return
            except Exception as _wk_err:
                await self._wake_failed(
                    "kanban notifier: wake-only delivery failed for %s (attempt %d/%d): %s" if is_push
                    else "kanban notifier: wake self-post failed for %s (attempt %d/%d): %s",
                    _wk_err,
                )
                return

        # Delivery complete: advance the cursor (the dedup mechanism).
        if wake_payloads and self.d.get("tui_notice"):
            await self._settle_tui_sibling()
        await self.advance()
        if not is_push:
            self.clear_failures()
        # advance/ack removes archived subscriptions only after all events drain.
