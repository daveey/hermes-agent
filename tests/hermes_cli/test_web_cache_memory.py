"""Retained allocation bounds for repeated dashboard reads, not just key counts."""

import gc
import tracemalloc

from hermes_cli.swr_cache import SWRCache


def test_repeated_rich_session_pages_have_a_byte_budget():
    cache = SWRCache(30, 60, max_entries=64, max_bytes=256 * 1024)
    tracemalloc.start()
    try:
        for i in range(200):
            result = cache.get_or_compute(i, lambda: {"sessions": [
                {"id": str(i), "system_prompt": str(i) + "x" * 65536}]})
            assert result["sessions"][0]["id"] == str(i)
        del result
        gc.collect()
        retained, _ = tracemalloc.get_traced_memory()
        assert retained < 1024 * 1024
        assert cache.stats()["bytes"] <= cache.max_bytes
        assert cache.stats()["entries"] < cache.max_entries
        cache.clear()
        assert cache.stats()["bytes"] == 0
    finally:
        tracemalloc.stop()


def test_byte_eviction_is_lru_and_oversized_result_is_still_returned():
    cache = SWRCache(30, 60, max_entries=10, max_bytes=2400)
    compute = lambda: "x" * 1000
    cache.get_or_compute("a", compute)
    cache.get_or_compute("b", compute)
    cache.get_or_compute("a", lambda: "wrong")
    cache.get_or_compute("c", compute)
    assert list(cache._entries) == ["a", "c"]
    assert cache.get_or_compute("huge", lambda: "y" * 10000) == "y" * 10000
    assert list(cache._entries) == ["a", "c"]
    cache.invalidate("a")
    assert cache.stats()["bytes"] < 1200


def test_expired_and_replaced_entries_release_byte_accounting():
    now = [0.0]
    cache = SWRCache(1, 2, max_bytes=4096, clock=lambda: now[0])
    cache.get_or_compute("page", lambda: {"timeline": ["x" * 1000]})
    now[0] = 3.0
    assert cache.get_or_compute("page", lambda: {"timeline": []}) == {"timeline": []}
    assert cache.stats()["bytes"] < 1000
    cache.invalidate()
    assert cache.stats()["bytes"] == 0

def test_refresh_fanout_is_bounded_and_oversized_refresh_drops_old_value():
    import threading
    from tests.waiting import wait_until

    now = [0.0]
    cache = SWRCache(1, 60, max_bytes=4096, max_refreshes=2, clock=lambda: now[0])
    for key in range(5):
        cache.get_or_compute(key, lambda: "small")
    now[0] = 2.0
    release = threading.Event()

    def refresh():
        assert release.wait(timeout=5)
        return "large" * 10000

    try:
        for key in range(5):
            assert cache.get_or_compute(key, refresh) == "small"
        assert cache.stats()["refreshing"] == 2
    finally:
        release.set()
    assert wait_until(lambda: cache.stats()["refreshing"] == 0, timeout=5)
    assert cache.stats()["entries"] == 3
    assert not cache._key_locks


def test_sidebar_caches_bound_bytes_not_only_variant_counts(monkeypatch):
    from hermes_cli.web_routers import profiles

    monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_MAX_BYTES", 128 * 1024)
    profiles._sidebar_profile_cache_clear()
    calls = []

    @profiles._sidebar_singleflight_cache
    def scan(variant):
        calls.append(variant)
        return {"recents": [{"preview": str(variant) + "x" * 65536}]}

    try:
        for i in range(20):
            payload = scan(i)
            profiles._sidebar_profile_cache_put((str(i), None), payload)
        assert len(profiles._SIDEBAR_PROFILE_CACHE) == 1
        assert profiles._sidebar_profile_cache_get(("0", None)) is None
        assert profiles._sidebar_profile_cache_get(("19", None)) == payload
        scan(0)
        assert calls.count(0) == 2
    finally:
        profiles._sidebar_profile_cache_clear()

def test_snapshot_allocation_is_measured_after_copy():
    from hermes_cli.swr_cache import _retained_size
    value = [None] * 1000
    budget = _retained_size(("page", value), 100000)
    cache = SWRCache(30, 60, max_bytes=budget)
    assert cache.get_or_compute("page", lambda: value) == value
    assert sum(_retained_size((key, entry.value), 100000)
               for key, entry in cache._entries.items()) <= budget


def test_builtin_subclasses_are_returned_without_retention():
    class Payload(list):
        extra: bytearray
    value = Payload()
    value.extra = bytearray(1000000)
    cache = SWRCache(30, 60, max_bytes=1000)
    assert cache.get_or_compute("page", lambda: value) is value
    assert len(cache) == 0


def test_newer_oversized_cold_result_supersedes_old_refresh():
    import threading
    from tests.waiting import wait_until
    now = [0.0]
    cache = SWRCache(1, 3, max_bytes=1000, clock=lambda: now[0])
    cache.get_or_compute("page", lambda: "initial")
    started, release = threading.Event(), threading.Event()

    def old_refresh():
        started.set()
        assert release.wait(5)
        return "obsolete"

    now[0] = 2.0
    try:
        assert cache.get_or_compute("page", old_refresh) == "initial"
        assert started.wait(5)
        now[0] = 4.0
        assert cache.get_or_compute("page", lambda: "x" * 10000) == "x" * 10000
    finally:
        release.set()
    assert wait_until(lambda: cache.stats()["refreshing"] == 0, timeout=5)
    assert cache.get_or_compute("page", lambda: "current") == "current"


def test_sidebar_snapshot_allocation_is_measured_after_copy(monkeypatch):
    from hermes_cli.swr_cache import _retained_size
    from hermes_cli.web_routers import profiles
    value = [None] * 1000
    key = ("page", None)
    budget = _retained_size((key, value), 100000)
    monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_MAX_BYTES", budget)
    profiles._sidebar_profile_cache_clear()
    try:
        profiles._sidebar_profile_cache_put(key, value)
        assert sum(_retained_size((k, item[1]), 100000)
                   for k, item in profiles._SIDEBAR_PROFILE_CACHE.items()) <= budget

        calls = []
        @profiles._sidebar_singleflight_cache
        def scan():
            calls.append(1)
            return value
        scan_key = ()
        monkeypatch.setattr(profiles, "_SIDEBAR_CACHE_MAX_BYTES",
                            _retained_size((scan_key, value), 100000))
        assert scan() == value
        assert scan() == value
        assert len(calls) == 2
    finally:
        profiles._sidebar_profile_cache_clear()
