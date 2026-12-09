"""Single-slot pre-warmed AIAgent pool for instant new-session startup.

Pre-builds one spare ``AIAgent`` for the launch profile off the request path so
the next fresh ``session.create`` + ``prompt.submit`` skips synchronous
``AIAgent.__init__()`` (tool check_fn probes, deferral assembly, memory provider
init, prompt/compressor wiring).

Safety invariants:
- Launch profile only (``profile_home is None``) — never crosses profile or
  secret boundaries.
- Exact fingerprint match (platform, user_id, config version, configured model
  target, compression config signature, tool registry generation, check_fn cache
  epoch, rule/session env flags, startup skills) plus bounded TTL; any drift
  discards and closes the stale spare cleanly.
- Every session-specific field (``session_id``, ``session_start``,
  ``session_cwd``, ``_context_cwd_is_launch_artifact``, ``_subdirectory_hints``,
  ``_cached_system_prompt``, ``_todo_store``, callbacks, memory manager session
  binding, context compressor session binding) is cleanly rebound before attach.
- Clean teardown on gateway shutdown (``shutdown_warm_agent_pool``) closes any
  parked spare and prevents further background replenishment.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

_DEFAULT_WARM_TTL_S = 600.0
_DEFAULT_REPLENISH_DELAY_S = 0.25


@dataclass
class _WarmSlot:
    agent: Any
    fingerprint: tuple[Any, ...]
    created_at: float


_pool_lock = threading.Lock()
_slot: Optional[_WarmSlot] = None
_replenishing: bool = False
_shutting_down: bool = False


def _warm_pool_cfg(server: Any) -> dict[str, Any]:
    with contextlib.suppress(Exception):
        cfg = server._load_cfg() if server is not None else {}
        if isinstance(cfg, dict) and isinstance(cfg.get("tui_gateway"), dict):
            return cfg["tui_gateway"]
    return {}


def warm_pool_enabled(server: Any = None) -> bool:
    raw = _warm_pool_cfg(server).get("warm_agent_pool", True)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def warm_pool_ttl_seconds(server: Any = None) -> float:
    raw = _warm_pool_cfg(server).get("warm_agent_pool_ttl_s")
    if raw is not None and str(raw).strip():
        with contextlib.suppress(TypeError, ValueError):
            val = float(raw)
            if val > 0:
                return val
    return _DEFAULT_WARM_TTL_S


def _close_agent_quietly(agent: Any) -> None:
    if agent is None:
        return
    with contextlib.suppress(Exception):
        if hasattr(agent, "close"):
            agent.close()


def _parse_startup_skills(server: Any) -> tuple[str, ...]:
    parser = getattr(server, "_parse_tui_skills_env", None)
    if callable(parser):
        with contextlib.suppress(Exception):
            return tuple(parser() or ())
    return ()


def is_session_warm_eligible(server: Any, session: dict) -> bool:
    """True when ``session`` is a fresh launch-profile session that can safely
    pop and rebind a pre-warmed spare ``AIAgent``."""
    if not warm_pool_enabled(server):
        return False
    with _pool_lock:
        if _shutting_down:
            return False
    if not isinstance(session, dict):
        return False
    if session.get("profile_home"):
        return False
    if session.get("resume_session_id") or session.get("resume_runtime_overrides"):
        return False
    if session.get("model_override"):
        return False
    if session.get("create_reasoning_override") is not None:
        return False
    if session.get("create_service_tier_override") is not None:
        return False
    if session.get("parent_session_id") or session.get("seeded") or session.get("history"):
        return False
    if _parse_startup_skills(server):
        return False
    with contextlib.suppress(Exception):
        from tui_gateway.synthetic_turn import synth_turn_armed
        if synth_turn_armed():
            return False
    return True


def compute_warm_fingerprint(
    server: Any, *, platform: str, user_id: Optional[str],
) -> Optional[tuple[Any, ...]]:
    """Fingerprint of everything baked into a launch-profile spare ``AIAgent``.
    Returns ``None`` if the fingerprint cannot be computed reliably."""
    try:
        from hermes_cli.config import get_config_path
        from hermes_cli.config_backend import config_version
        from hermes_constants import get_hermes_home
        from tools.registry import check_fn_cache_epoch, registry

        try:
            cfg_fp = config_version(get_config_path())
        except (FileNotFoundError, OSError, ImportError):
            cfg_fp = None
        model_target = server._config_model_target()
        cfg = server._load_cfg() or {}
        comp_sig_fn = getattr(server, "_tui_compression_config_signature", None)
        compression_sig = comp_sig_fn(cfg) if callable(comp_sig_fn) else None
        ignore_rules = server.is_truthy_value(os.environ.get("HERMES_IGNORE_RULES"))
        pass_session_id = server.is_truthy_value(os.environ.get("HERMES_TUI_PASS_SESSION_ID"))
        startup_skills = _parse_startup_skills(server)
        return (
            str(get_hermes_home()),
            str(platform or ""),
            user_id,
            cfg_fp,
            model_target,
            compression_sig,
            registry._generation,
            check_fn_cache_epoch(),
            bool(ignore_rules),
            bool(pass_session_id),
            startup_skills,
        )
    except Exception:
        logger.debug("warm_agent_pool: fingerprint computation failed", exc_info=True)
        return None


def _rebind_warm_agent(server: Any, agent: Any, sid: str, key: str, current: dict) -> Any:
    """Bind all session-specific identity, cwd, callbacks, memory, and context
    compressor state onto a freshly popped spare ``AIAgent``."""
    from agent.agent_init_session import _publish_session_id
    from agent.runtime_cwd import scope_terminal_cwd
    from agent.subdirectory_hints import SubdirectoryHintTracker
    from hermes_constants import get_hermes_home
    from tools.todo_tool import TodoStore

    agent.session_start = datetime.now()
    agent.session_id = key
    _publish_session_id(key)

    cwd = server._session_cwd(current)
    agent.session_cwd = cwd or None
    agent._context_cwd_is_launch_artifact = bool(server._context_cwd_is_launch_artifact(current))
    working_dir = agent.session_cwd or scope_terminal_cwd() or None
    agent._subdirectory_hints = SubdirectoryHintTracker(
        working_dir=working_dir,
        enabled=not getattr(agent, "skip_context_files", False),
    )

    agent._cached_system_prompt = None
    agent._session_db_created = False
    agent._parent_session_id = current.get("parent_session_id")
    agent._todo_store = TodoStore()

    # Rebind all session-scoped callbacks (each closes over the real UI `sid`).
    for cb_name, cb_fn in server._agent_cbs(sid).items():
        setattr(agent, cb_name, cb_fn)

    # Rebind external memory provider(s) to the real session_id (no teardown needed).
    mem_mgr = getattr(agent, "_memory_manager", None)
    if mem_mgr is not None:
        on_switch = getattr(mem_mgr, "on_session_switch", None)
        if callable(on_switch):
            on_switch(key, parent_session_id="", reset=True)

    # Rebind context engine / compressor to the real session_id.
    cc = getattr(agent, "context_compressor", None)
    if cc is not None:
        bind_state = getattr(cc, "bind_session_state", None)
        if callable(bind_state):
            from agent.conversation_compression import context_engine_persistence, context_engine_session_db
            with contextlib.suppress(Exception):
                bind_state(
                    session_db=context_engine_session_db(agent, getattr(agent, "_session_db", None)),
                    session_id=key,
                    **context_engine_persistence(bind_state, getattr(agent, "persistence", None)),
                )
        on_start = getattr(cc, "on_session_start", None)
        if callable(on_start):
            with contextlib.suppress(Exception):
                on_start(
                    key,
                    hermes_home=str(get_hermes_home()),
                    platform=getattr(agent, "platform", None) or "cli",
                    model=getattr(agent, "model", "") or "",
                    context_length=getattr(cc, "context_length", 0),
                    conversation_id=getattr(agent, "_gateway_session_key", None),
                )

    return agent


def pop_warm_agent(server: Any, sid: str, key: str, current: dict) -> Any:
    """Pop and rebind a matching pre-warmed spare ``AIAgent``, or return ``None``.

    Must be called with the launch profile scope bound (same scope as
    ``_start_agent_build``). Any stale or mismatched spare is evicted and closed.
    """
    if not is_session_warm_eligible(server, current):
        return None
    platform = server._session_source(current)
    user_id = server._session_auth_user_id(current)
    target_fp = compute_warm_fingerprint(server, platform=platform, user_id=user_id)
    if target_fp is None:
        return None

    ttl = warm_pool_ttl_seconds(server)
    now = time.monotonic()
    stale_agent = None
    candidate = None

    with _pool_lock:
        global _slot
        if _slot is None:
            return None
        slot = _slot
        _slot = None
        if (now - slot.created_at) <= ttl and slot.fingerprint == target_fp:
            candidate = slot.agent
        else:
            stale_agent = slot.agent

    if stale_agent is not None:
        logger.debug("warm_agent_pool: evicting stale/mismatched spare agent")
        _close_agent_quietly(stale_agent)
        return None

    try:
        agent = _rebind_warm_agent(server, candidate, sid, key, current)
        logger.info("warm_agent_pool: hit for session=%s (platform=%s)", key, platform)
        return agent
    except Exception:
        logger.warning("warm_agent_pool: rebind failed for session=%s; falling back to cold build",
                       key, exc_info=True)
        _close_agent_quietly(candidate)
        return None


def schedule_warm_replenish(
    server: Any, *, platform: str, user_id: Optional[str], delay: float = _DEFAULT_REPLENISH_DELAY_S,
) -> None:
    """Schedule background construction of one spare launch-profile ``AIAgent``.

    At most one replenish runs at a time; no-op when disabled, shutting down, or
    a spare is already parked.
    """
    if not warm_pool_enabled(server):
        return
    with contextlib.suppress(Exception):
        from tui_gateway.synthetic_turn import synth_turn_armed
        if synth_turn_armed():
            return
    with _pool_lock:
        global _replenishing
        if _shutting_down or _slot is not None or _replenishing:
            return
        _replenishing = True

    def _run() -> None:
        global _slot, _replenishing
        scopes = None
        built_agent = None
        try:
            with _pool_lock:
                if _shutting_down or _slot is not None:
                    return
            from hermes_cli.profiles_run_elsewhere import require_home_runs_here
            require_home_runs_here(None)
            scopes = server._bind_build_profile_scopes(None)
            fp_before = compute_warm_fingerprint(server, platform=platform, user_id=user_id)
            if fp_before is None:
                return
            warm_sid = f"__warm_{int(time.monotonic() * 1000)}"
            warm_key = server._new_session_key()
            built_agent = server._make_agent(
                warm_sid, warm_key,
                platform_override=platform,
                cwd_override=None,
                auth_user_id=user_id,
                context_cwd_is_launch_artifact=True,
            )
            fp_after = compute_warm_fingerprint(server, platform=platform, user_id=user_id)
            if fp_after != fp_before:
                _close_agent_quietly(built_agent)
                built_agent = None
                return
            parked = False
            with _pool_lock:
                if not _shutting_down and _slot is None:
                    _slot = _WarmSlot(
                        agent=built_agent,
                        fingerprint=fp_after,
                        created_at=time.monotonic(),
                    )
                    parked = True
            if parked:
                built_agent = None
                logger.debug("warm_agent_pool: spare agent ready (platform=%s)", platform)
            else:
                _close_agent_quietly(built_agent)
                built_agent = None
        except Exception:
            logger.debug("warm_agent_pool: background replenish skipped", exc_info=True)
            _close_agent_quietly(built_agent)
        finally:
            if scopes is not None:
                server._release_build_profile_scopes(scopes)
            with _pool_lock:
                _replenishing = False

    if delay > 0:
        timer = threading.Timer(delay, _run)
        timer.daemon = True
        timer.name = "warm-agent-replenish"
        timer.start()
    else:
        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(_run, name="warm-agent-replenish").start()


def invalidate_warm_agent() -> None:
    """Discard and close any parked spare agent (e.g. after config/model reload)."""
    with _pool_lock:
        global _slot
        stale = _slot.agent if _slot is not None else None
        _slot = None
    _close_agent_quietly(stale)


def shutdown_warm_agent_pool() -> None:
    """Close any parked spare agent and stop future background replenishes."""
    with _pool_lock:
        global _slot, _shutting_down
        _shutting_down = True
        stale = _slot.agent if _slot is not None else None
        _slot = None
    _close_agent_quietly(stale)


def reset_warm_agent_pool() -> None:
    """Test helper: clear shutdown flag and close any parked spare agent."""
    with _pool_lock:
        global _slot, _shutting_down, _replenishing
        _shutting_down = False
        _replenishing = False
        stale = _slot.agent if _slot is not None else None
        _slot = None
    _close_agent_quietly(stale)
