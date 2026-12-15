"""Durable backlog recovery after listener readiness, retaining each owner's work."""
import logging
import time

logger = logging.getLogger(__name__)


async def recover_authority_sessions(runner, authority):
    from gateway.session_authorities import async_owner_scope
    from gateway.session_local_startup import recover_local_sessions_async
    from gateway.platforms.webhook_ingress import recover_webhook_finalizations
    from gateway.run_runtime import recover_profile_native_sessions

    if getattr(authority, 'retiring', False) or getattr(authority, 'retired', False) or getattr(runner, '_draining', False):
        return {}
    t0 = time.monotonic()
    async with async_owner_scope(authority):
        await recover_local_sessions_async(authority, schedule=True)
        local_s = time.monotonic() - t0
        if getattr(authority, 'retiring', False) or getattr(authority, 'retired', False) or getattr(runner, '_draining', False):
            return {}
        t_webhook = time.monotonic()
        await recover_webhook_finalizations(authority)
        webhook_s = time.monotonic() - t_webhook
    if getattr(authority, 'retiring', False) or getattr(authority, 'retired', False) or getattr(runner, '_draining', False):
        return {}
    t_native = time.monotonic()
    results = await recover_profile_native_sessions(runner, authority)
    native_s = time.monotonic() - t_native
    total_s = time.monotonic() - t0
    log_fn = logger.warning if total_s >= 10.0 else logger.info
    log_fn('Gateway startup recovery for %s finished in %.2fs (local=%.2fs, webhook=%.2fs, native=%.2fs)',
           authority.profile_id, total_s, local_s, webhook_s, native_s)
    return results


def start_backlog_recovery(runner):
    """Start once, only after READY. Retirement joins tasks through its existing tracker.

    Never cancel a slow recovery to satisfy a startup deadline: its worker may be
    committing. New input still uses the normal per-session restore/admission fences.
    """
    from gateway.session_authorities import serving_authorities
    from gateway.session_runtime_workers import track_mutation

    if getattr(runner, '_startup_backlog_started', False):
        return
    if getattr(runner, 'session_runtime_descriptor', {}).get('state') != 'ready' or runner._draining:
        return
    runner._startup_backlog_started = True

    async def recover(authority):
        try:
            await recover_authority_sessions(runner, authority)
        except (OSError, RuntimeError, ValueError):
            logger.exception('Gateway background recovery failed for %s; durable backlog retained', authority.profile_id)

    for authority in serving_authorities(runner):
        task = track_mutation(authority, recover(authority))
        task.set_name('gateway-startup-backlog')
