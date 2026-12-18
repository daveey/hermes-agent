"""unserve -> serve-profile in one gateway process reopens a live Aurora store, not a closed cached handle."""
from types import SimpleNamespace

import pytest

from gateway.session_db_recovery import RecoverableHandleCache
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId
from persistence_assembly import close_stores_under, open_persistence, profile_scope


def _roundtrip(handle, sid: str) -> None:
    handle.sessions.create(NewSession(SessionId(sid), source="cli", model="m"))
    assert handle.sessions.get(SessionId(sid)).model == "m"


def _opener(scope):
    return lambda: open_persistence(scope, eager=True)


def test_cache_discards_handle_whose_shared_generation_was_force_closed(tmp_path):
    home = tmp_path / "profiles" / "sec"
    home.mkdir(parents=True)
    scope = profile_scope(home=home)
    cache = RecoverableHandleCache()
    first = cache.get(scope.profile_dir, _opener(scope))
    _roundtrip(first, "before")
    assert close_stores_under(home) >= 1
    second = cache.get(scope.profile_dir, _opener(scope))
    try:
        assert second is not None and second is not first
        _roundtrip(second, "after")
    finally:
        cache.close_all(lambda h: h.close())
        first.close()
        close_stores_under(home)


def test_evict_closes_and_forgets_the_cached_handle(tmp_path):
    home = tmp_path / "profiles" / "sec"
    home.mkdir(parents=True)
    scope = profile_scope(home=home)
    cache = RecoverableHandleCache()
    first = cache.get(scope.profile_dir, _opener(scope))
    closed = []
    assert cache.evict(scope.profile_dir, lambda h: (closed.append(h), h.close())) is True
    assert closed == [first]
    assert cache.evict(scope.profile_dir) is False
    second = cache.get(scope.profile_dir, _opener(scope))
    try:
        assert second is not first
        _roundtrip(second, "again")
    finally:
        cache.close_all(lambda h: h.close())
        close_stores_under(home)


@pytest.mark.asyncio
async def test_unserve_then_reserve_reopens_a_fresh_aurora_generation(tmp_path):
    from gateway.run_profile_reconcile import GatewayProfileReconcileMixin
    from gateway.runtime_ownership import process_ownership

    home = tmp_path / "profiles" / "sec"
    home.mkdir(parents=True)
    scope = profile_scope(home=home)
    store_cache, runner_cache = RecoverableHandleCache(), RecoverableHandleCache()
    stale = [c.get(scope.profile_dir, _opener(scope)) for c in (store_cache, runner_cache)]
    _roundtrip(stale[0], "before")
    process_ownership.reserve([home])
    runner = SimpleNamespace(
        _profile_failed_platforms={}, _profile_adapters={}, _served_profile_homes={"sec": home},
        _served_profile_signatures={}, _agent_cache={}, _evict_cached_agent=lambda key: None,
        config=SimpleNamespace(_runtime_profile_homes=(("sec", str(home)),)),
        session_store=SimpleNamespace(_db_handle_cache=store_cache), _session_db_handle_cache=runner_cache)
    fresh = []
    try:
        await GatewayProfileReconcileMixin._unserve_profile(runner, "sec", home)
        assert not store_cache.handles and not runner_cache.handles
        for n, cache in enumerate((store_cache, runner_cache)):
            handle = cache.get(scope.profile_dir, _opener(scope))
            fresh.append(handle)
            assert handle is not stale[n]
            _roundtrip(handle, f"after-{n}")
    finally:
        process_ownership.release(home)
        for cache in (store_cache, runner_cache):
            cache.close_all(lambda h: h.close())
        close_stores_under(home)
