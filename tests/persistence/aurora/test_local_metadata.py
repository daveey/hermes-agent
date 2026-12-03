"""Auxiliary Aurora metadata is durable and isolated, never a session-store fallback."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from persistence import PermanentStoreError, ProfileScope, StoreUnavailable
from persistence.aurora import AuroraBackend


def test_metadata_legacy_format_durability_and_no_session_tables(tmp_path):
    path = tmp_path / "aurora-coordination.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE coordination(namespace TEXT,key TEXT,value TEXT NOT NULL,PRIMARY KEY(namespace,key))")
        conn.execute("INSERT INTO coordination VALUES('state_meta','old',?)", (json.dumps("legacy"),))
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    backend = AuroraBackend()
    metadata = backend.open(scope).state_meta
    assert metadata.get("old") == "legacy"
    metadata.set("loop:a", "first")
    backend.close()
    with pytest.raises(StoreUnavailable):
        metadata.get("old")
    successor = AuroraBackend()
    assert successor.open(scope).state_meta.get("loop:a") == "first"
    successor.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("coordination",)]
    assert not (tmp_path / "state.db").exists()


def test_metadata_prefix_literal_ascii_case_and_insertion_order(tmp_path):
    backend = AuroraBackend()
    repo = backend.open(ProfileScope(profile_dir=tmp_path, name="default")).state_meta
    try:
        for key in ["loop:z", "LOOP:a", "loop_%:literal", "loopXXX", "löop:a", "LÖOP:b"]:
            repo.set(key, key)
        repo.set("loop:z", "updated")
        assert [(r.key, r.value) for r in repo.list_prefix("loop:")] == [
            ("loop:z", "updated"), ("LOOP:a", "LOOP:a"),
        ]
        assert [r.key for r in repo.list_prefix("loop_%")] == ["loop_%:literal"]
        assert [r.key for r in repo.list_prefix("löop:")] == ["löop:a"]
        for method in [repo.get, repo.list_prefix]:
            with pytest.raises(ValueError):
                method("")
        with pytest.raises(ValueError):
            repo.set("", "x")
        with pytest.raises(ValueError):
            repo.replace("", "a", "b")
    finally:
        backend.close()


def test_metadata_compare_and_set_across_independent_backends(tmp_path):
    scope = ProfileScope(profile_dir=tmp_path, name="default")
    backends = [AuroraBackend(), AuroraBackend()]
    repos = [backend.open(scope).state_meta for backend in backends]
    repos[0].set("key", "before")
    barrier = Barrier(2)

    def race(index):
        barrier.wait(timeout=5)
        return repos[index].replace("key", "before", str(index))

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, range(2)))
        assert sorted(results) == [False, True]
        assert repos[0].get("key") == str(results.index(True))
        assert not repos[1].replace("missing", "before", "after")
    finally:
        for backend in backends:
            backend.close()


def test_metadata_profile_isolation_and_read_only_no_create(tmp_path):
    backend = AuroraBackend()
    reader = AuroraBackend(read_only=True)
    one = ProfileScope(profile_dir=tmp_path / "one", name="one")
    two = ProfileScope(profile_dir=tmp_path / "two", name="two")
    try:
        read_repo = reader.open(two).state_meta
        assert read_repo.get("key") is None
        assert read_repo.list_prefix("loop:") == ()
        assert not two.profile_dir.exists()
        for write in [lambda: read_repo.set("key", "v"), lambda: read_repo.replace("key", "old", "v")]:
            with pytest.raises(PermanentStoreError):
                write()
        backend.open(one).state_meta.set("key", "one")
        assert read_repo.get("key") is None
        backend.open(two).state_meta.set("key", "two")
        assert read_repo.get("key") == "two"
        assert backend.open(one).state_meta.get("key") == "one"
    finally:
        backend.close()
        reader.close()
