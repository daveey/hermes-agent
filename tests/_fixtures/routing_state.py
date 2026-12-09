"""Historical local routing oracle, explicitly installed by unit tests only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from agent.class_routing.state import RoutingState as AuroraRoutingState, _cp_post, aurora_routing_config


class RoutingState(AuroraRoutingState):
    def __init__(self, path):
        self.path = Path(path)
        self._aurora = aurora_routing_config(self.path)
        if self._aurora is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def allocate(self, session_id, parent_session_id, level, candidates, version, excluded, prepare=None):
        """Allocate and persist atomically; aliases share one failover decision."""
        if self._aurora is not None:
            return self._allocate_cp(session_id, parent_session_id, level, candidates, version, excluded, prepare)
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("CREATE TABLE IF NOT EXISTS aliases (session TEXT PRIMARY KEY, root TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS routes (root TEXT, class TEXT, metadata TEXT NOT NULL, "
                       "PRIMARY KEY(root, class))")
            db.execute("CREATE TABLE IF NOT EXISTS counters (pool TEXT PRIMARY KEY, position INTEGER NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            try:
                result = self._allocate(db, session_id, parent_session_id, level, candidates, version, excluded)
                # Credentials/client must be usable before another process can
                # observe the replacement. Failure rolls back counters as well.
                if prepare is not None:
                    prepare(result)
                db.execute("COMMIT")
                return result
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def peek(self, session, level):
        """The lineage's current selection for ``level`` without creating or advancing state."""
        if self._aurora is not None:
            return _cp_post(self._aurora, "peek", {"namespace": self._aurora[2], "session": session,
                                                   "level": level}).get("metadata")
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            alias = db.execute("SELECT root FROM aliases WHERE session=?", (session,)).fetchone()
            row = db.execute("SELECT metadata FROM routes WHERE root=? AND class=?",
                             (alias[0] if alias else session, level)).fetchone()
        return json.loads(row[0]) if row else None

    def _allocate(self, db, session, parent, level, candidates, version, excluded):
        from agent.class_routing.policy import ModelRoutingError

        root = self._root(db, session, parent)
        row = db.execute("SELECT metadata FROM routes WHERE root=? AND class=?", (root, level)).fetchone()
        if row:
            previous = json.loads(row[0])
            identity = previous["selected_provider"], previous["selected_model"]
            allowed = any((r["provider"], r["model"]) == identity and
                          r["billing"] == previous["billing_group"] for r in candidates)
            if identity not in excluded:
                if not allowed:
                    raise ModelRoutingError("Sticky route is no longer eligible; explicit failure selection required")
                return previous
        if not candidates:
            raise ModelRoutingError(f"No eligible {level} routes under billing/capability policy")
        route = self._choose(db, level, candidates, version)
        metadata = {"requested_class": level, "policy_version": version,
                    "selected_provider": route["provider"], "selected_model": route["model"],
                    "billing_group": route["billing"], "reason": "same-class-failover" if row else "allocation"}
        db.execute("INSERT OR REPLACE INTO routes VALUES (?, ?, ?)", (root, level, json.dumps(metadata)))
        return metadata

    @staticmethod
    def _root(db, session, parent):
        row = db.execute("SELECT root FROM aliases WHERE session=?", (session,)).fetchone()
        if row:
            return row[0]
        root = session
        if parent:
            row = db.execute("SELECT root FROM aliases WHERE session=?", (parent,)).fetchone()
            root = row[0] if row else parent
            db.execute("INSERT OR IGNORE INTO aliases VALUES (?, ?)", (parent, root))
        db.execute("INSERT INTO aliases VALUES (?, ?)", (session, root))
        return root

    @staticmethod
    def _choose(db, level, candidates, version):
        # Provider weights, not route/account counts, determine traffic share.
        subscriptions = [r for r in candidates if r["billing"] == "subscription"]
        candidates = subscriptions or candidates
        groups = {}
        for route in candidates:
            groups.setdefault(route["provider"], []).append(route)
        cycle = [p for p in sorted(groups) for _ in range(groups[p][0]["weight"])]
        pool = json.dumps([version, level, [(p, groups[p][0]["weight"]) for p in sorted(groups)]])
        row = db.execute("SELECT position FROM counters WHERE pool=?", (pool,)).fetchone()
        position = row[0] if row else 0
        provider = cycle[position % len(cycle)]
        db.execute("INSERT OR REPLACE INTO counters VALUES (?, ?)", (pool, position + 1))
        return min(groups[provider], key=lambda r: r["model"])


@pytest.fixture
def local_routing(monkeypatch):
    from agent.class_routing import selection, state
    monkeypatch.setattr(selection, "RoutingState", RoutingState)
    monkeypatch.setattr(state, "RoutingState", RoutingState)
