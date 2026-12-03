"""Resume every crash/restart-interrupted Desktop turn when the backend starts.

Auto-continue (``session_auto_continue._maybe_schedule_auto_continue``) only fires from ``session.resume``, i.e. when
the user re-opens each interrupted session. After an app restart or ``hermes update`` that means visiting every
session that was mid-turn and telling it to continue. With ``desktop.auto_continue.resume_on_startup`` (default on)
the backend does that itself at boot: for each fresh turn marker (``turn_marker``) whose writer process is gone, it runs
an in-process ``session.resume`` — the same handler the Desktop calls — which schedules the continuation turn. The
sessions run detached until a client attaches; opening one later reuses the live session and streams the turn.

All the existing auto-continue guards still apply inside ``session.resume`` (freshness window, ``max_attempts``
crash-loop breaker, live-writer ownership, hosted-room exclusion); this module only pre-filters to avoid resuming
sessions that would not continue anyway. After boot a passive observer keeps checking interrupted turns:
writers can exit or publish new markers long after the initial marker scan becomes empty. Recovery still
enters the normal session.resume admission path.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from tui_gateway.turn_marker import (
    _load,
    _marker_path,
    clear_turn_marker,
    marker_writer_state,
    read_turn_marker,
)

logger = logging.getLogger(__name__)

_ids = itertools.count(1)


def _settings(cfg: dict | None) -> tuple[bool, float, int, float]:
    """(resume_on_startup, freshness seconds, max_attempts, startup delay seconds) from ``desktop.auto_continue``."""
    desktop = (cfg or {}).get("desktop")
    ac = desktop.get("auto_continue") if isinstance(desktop, dict) else None
    ac = ac if isinstance(ac, dict) else {}
    enabled = ac.get("enabled", True) not in (False, "false", "False", 0, "0", "off", "no")
    # On by default: a chat a restart interrupted continues even when no Desktop reopens it.
    # ``resume_on_startup: false`` turns it off.
    on_start = ac.get("resume_on_startup", True) in (True, "true", "True", 1, "1", "on", "yes")
    try:
        fresh = max(0.0, float(ac.get("freshness_minutes", 15))) * 60.0
    except (TypeError, ValueError):
        fresh = 15 * 60.0
    try:
        attempts = max(0, int(ac.get("max_attempts", 2)))
    except (TypeError, ValueError):
        attempts = 2
    try:
        delay = max(0.0, float(ac.get("resume_on_startup_delay_seconds", 5)))
    except (TypeError, ValueError):
        delay = 5.0
    return enabled and on_start, fresh, attempts, delay


def _homes(home: Path) -> list[tuple[str | None, Path]]:
    """The launch home plus every named profile under it: markers are stored per HERMES_HOME."""
    out: list[tuple[str | None, Path]] = [(None, home)]
    with_profiles = home / "profiles"
    if with_profiles.is_dir():
        for p in sorted(with_profiles.iterdir()):
            if p.is_dir() and _marker_path(p).exists():
                out.append((p.name, p))
    return out


def _skip_reason(m: dict | None, now: float, fresh: float, max_attempts: int) -> str | None:
    """Why the sweep leaves this marker alone, or None when it resumes it."""
    if m is None:
        return "unreadable or empty prompt"
    if not m.get("auto_continue", True):
        return "auto_continue off (a tool already ran in an at-most-once turn, or its owner recovers it)"
    if now - float(m.get("started_at") or 0.0) > fresh:
        return f"older than the {fresh / 60:.0f} min freshness window"
    if m["attempts"] >= max_attempts:
        return f"attempt cap reached ({m['attempts']}/{max_attempts})"
    if marker_writer_state(m) == "alive":
        return f"writer pid {m.get('writer_pid')} is still alive"
    return None


def pending_resumes(home: Path, cfg: dict | None, *, now: float | None = None,
                    log_skips: bool = True,
                    logged_skips: dict[tuple[str, str], str] | None = None) -> list[dict[str, Any]]:
    """Markers the sweep would resume: fresh, auto-continuable, under the attempt cap, writer process gone."""
    _, fresh, max_attempts, _ = _settings(cfg)
    now = time.time() if now is None else now
    out = []
    seen_skips: set[tuple[str, str]] = set()
    for profile, h in _homes(home):
        for key in list(_load(_marker_path(h))):
            m = read_turn_marker(h, key)
            if (why := _skip_reason(m, now, fresh, max_attempts)) is not None:
                skip_id = (str(h), key)
                seen_skips.add(skip_id)
                if log_skips and (logged_skips is None or logged_skips.get(skip_id) != why):
                    logger.info("startup resume: marker %s (profile=%s) skipped: %s", key, profile or "default", why)
                    if logged_skips is not None:
                        logged_skips[skip_id] = why
                continue
            out.append({"profile": profile, "home": str(h), "session_key": key, "started_at": m["started_at"]})
    if logged_skips is not None:
        for stale in set(logged_skips) - seen_skips:
            logged_skips.pop(stale, None)
    out.sort(key=lambda r: r["started_at"], reverse=True)
    return out


def _session_deleted(err: Any) -> bool:
    """``session.resume``'s typed refusal for a session whose deletion fence the selected store holds."""
    data = err.get("data") if isinstance(err, dict) else None
    return isinstance(data, dict) and data.get("reason") == "session_deleted"


_PERMANENT_RESUME_ERROR_CODES = frozenset({4007, 4130, 4132})


def _row_retryable(err: Any, res: Any, scheduled: bool) -> bool:
    """True when an unscheduled outcome deserves an observer backoff retry rather than settling quietly."""
    if scheduled:
        return False
    if isinstance(err, dict):
        return err.get("code") not in _PERMANENT_RESUME_ERROR_CODES
    if isinstance(res, dict):
        if res.get("running") or res.get("auto_continue_pending") or res.get("source") == "bot_room":
            return False
    return True


def resume_interrupted_sessions(
    resume: Callable[[str, dict], Any],
    home: Path,
    cfg: dict | None,
    *,
    skip_keys: set[tuple[str, str]] | None = None,
    logged_skips: dict[tuple[str, str], str] | None = None,
) -> list[dict]:
    """Call ``resume(rid, params)`` (the ``session.resume`` handler) for each pending marker; returns outcomes."""
    results = []
    for row in pending_resumes(home, cfg, logged_skips=logged_skips):
        if skip_keys and (row["home"], row["session_key"]) in skip_keys:
            continue
        params: dict[str, Any] = {"session_id": row["session_key"], "omit_messages": True}
        if row["profile"]:
            params["profile"] = row["profile"]
        try:
            env = resume(f"startup-resume-{next(_ids)}", params) or {}
        except Exception as exc:  # health: allow BLE001 -- one bad session must not stop the rest
            logger.warning("startup resume of %s failed", row["session_key"], exc_info=True)
            results.append({**row, "ok": False, "error": str(exc), "retryable": True})
            continue
        err = env.get("error") if isinstance(env, dict) else None
        res = env.get("result") if isinstance(env, dict) else None
        if _session_deleted(err):
            clear_turn_marker(row["home"], row["session_key"])
            logger.info("startup resume %s (profile=%s): skipped, session was deleted; turn marker retired",
                        row["session_key"], row["profile"] or "default")
            results.append({**row, "ok": True, "scheduled": False, "deleted": True, "retryable": False})
            continue
        scheduled = bool(isinstance(res, dict) and res.get("auto_continue"))
        retryable = _row_retryable(err, res, scheduled)
        logger.info("startup resume %s (profile=%s): %s", row["session_key"], row["profile"] or "default",
                    "auto-continue scheduled" if scheduled else (err or "resumed, no continuation scheduled"))
        results.append({**row, "ok": err is None, "scheduled": scheduled, "retryable": retryable,
                        **({"error": err} if err else {})})
    return results


def _markers_remain(home: Path, cfg: dict | None, *, skip_keys: set[tuple[str, str]] | None = None) -> bool:
    # Include live writers: they can still be retiring during the first boot sweep.
    _, fresh, max_attempts, _ = _settings(cfg)
    now = time.time()
    return any(entry.get("auto_continue", True)
               and not (skip_keys and (str(h), key) in skip_keys)
               and now - float(entry.get("started_at") or 0.0) <= fresh
               and int(entry.get("attempts") or 0) < max_attempts
               for _, h in _homes(home) for key in _load(_marker_path(h))
               if (entry := read_turn_marker(h, key)) is not None)


def _observe_markers(handler: Callable, home: Path, cfg: dict, stopped: threading.Event,
                     *, skip_keys: set[tuple[str, str]] | None = None,
                     logged_skips: dict[tuple[str, str], str] | None = None) -> None:
    """Passive lifetime observer; transient refusals back off without spamming permanent skips."""
    permanent = set(skip_keys) if skip_keys else set()
    skips = logged_skips if logged_skips is not None else {}
    retry_delay = 5.0
    while not stopped.is_set():
        try:
            wait = retry_delay if _markers_remain(home, cfg, skip_keys=permanent) else 30.0
        except Exception:  # health: allow BLE001 -- observer loop stays alive across transient read errors
            logger.exception("startup resume observer iteration failed")
            wait = 30.0
        time.sleep(wait)
        if stopped.is_set():
            break
        try:
            from gateway.code_skew import detect_code_skew
            from hermes_cli.config import load_config

            cfg = load_config()
            if not _settings(cfg)[0] or detect_code_skew() is not None:
                retry_delay = 30.0
                continue
            done = resume_interrupted_sessions(handler, home, cfg, skip_keys=permanent, logged_skips=skips)
            for row in done:
                if not row.get("scheduled") and not row.get("deleted") and not row.get("retryable"):
                    permanent.add((row["home"], row["session_key"]))
            if any(row.get("retryable") for row in done):
                retry_delay = min(300.0, retry_delay * 2)
                logger.warning("startup resume: interrupted turns remain unscheduled; retry in %.0fs", retry_delay)
            else:
                retry_delay = 5.0
        except Exception:  # health: allow BLE001 -- observer loop backs off on unexpected errors
            logger.exception("startup resume observer iteration failed")
            retry_delay = min(300.0, max(30.0, retry_delay * 2))


def start_startup_resume_sweep(*, stop: threading.Event | None = None) -> threading.Thread | None:
    """Backend boot hook: run the sweep on a daemon thread after a short settle delay (no-op unless enabled)."""
    from hermes_constants import get_hermes_home
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
    except Exception:  # health: allow BLE001 -- config read failure disables boot sweep without crashing startup
        logger.debug("startup resume: config unavailable", exc_info=True)
        return None
    enabled, _, _, delay = _settings(cfg)
    if not enabled:
        return None

    home = Path(get_hermes_home())
    stopped = stop or threading.Event()

    def handler(rid, params):
        from tui_gateway import server
        from tui_gateway.transport import bind_transport, reset_transport
        resume = server._methods.get("session.resume")
        if resume is None:
            raise RuntimeError("startup resume: session.resume handler not installed")
        # Detached boot resume has no WebSocket client; bind the drop sentinel and refuse draft
        # materialization so startup recovery stays evictable, never writes RPC frames to stdout,
        # and never resurrects deleted Desktop sessions.
        token = bind_transport(server._detached_ws_transport)
        try:
            return resume(rid, {**params, "materialize": False})
        finally:
            reset_transport(token)

    def _run() -> None:
        if delay > 0:
            time.sleep(delay)
        if stopped.is_set():
            return
        permanent: set[tuple[str, str]] = set()
        logged_skips: dict[tuple[str, str], str] = {}
        try:
            done = resume_interrupted_sessions(handler, home, cfg, logged_skips=logged_skips)
            for row in done:
                if not row.get("scheduled") and not row.get("deleted") and not row.get("retryable"):
                    permanent.add((row["home"], row["session_key"]))
            if done:
                logger.info("startup resume: %d interrupted session(s) processed", len(done))
        except Exception:  # health: allow BLE001 -- boot sweep errors must not kill the observer thread
            logger.exception("startup resume sweep failed")
        _observe_markers(handler, home, cfg, stopped, skip_keys=permanent, logged_skips=logged_skips)

    from agent.memory_provider import spawn_context_thread
    t = spawn_context_thread(_run, name="startup-resume-sweep")
    t.start()
    return t
