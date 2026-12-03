"""Process-safe provider allocation and session lineage (no credentials or prompts).

With Aurora primary (``HERMES_AURORA_PRIMARY``/``HERMES_AURORA_STORES`` from the environment, ``.env`` or
``aurora-cp.env``) the live ``<HERMES_HOME>/model-routing.sqlite3`` path is served by the control plane's
``/v1/stores/model-routing/*`` store (Postgres ``aux_routing_*``), so every gateway, worker and CLI on a
host shares one lineage table with the fleet. Without Aurora, or for any non-live path (tests, scratch), the
SQLite file is the store. There is no SQLite fallback once Aurora is selected: a split store would hand two
processes of one lineage different sticky routes.
"""
from __future__ import annotations

import json
import os
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_DEFAULT_CP_URL = "http://127.0.0.1:8780"
_CP_TIMEOUT_SECONDS = 10.0
_COMMIT_RETRIES = 4
_ENV_FILE_CACHE: dict[str, tuple[int, dict[str, str]]] = {}


def _read_env_file(path: Path) -> dict[str, str]:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        return {}
    cached = _ENV_FILE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]
    parsed: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v:
                    parsed[k] = v
    except OSError:
        return {}
    _ENV_FILE_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def _hermes_roots() -> list[Path]:
    """Hermes roots whose ``model-routing.sqlite3`` / ``profiles/<name>`` files are live.

    The process root comes from ``HERMES_HOME`` the way the rest of Hermes derives it (``<root>/profiles/<name>``
    names ``<root>``, any other home is its own root), so a profile launch and a root launch agree on custom roots.
    """
    from hermes_constants import get_default_hermes_root

    roots: list[Path] = []
    for root in (get_default_hermes_root(), Path.home() / ".hermes"):  # health: allow HX001 -- native root beside HERMES_HOME
        resolved = root.expanduser().resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _live_namespace(path: Path) -> str | None:
    """The store namespace when ``path`` is a live routing file (home or profile), else None.

    A profile file is checked before the root file so that ``HERMES_HOME=<root>/profiles/<name>`` (whose own
    routing file *is* that profile's) never degrades to ``default``.
    """
    resolved = path.expanduser().resolve()
    roots = _hermes_roots()
    for root in roots:
        try:
            rel = resolved.relative_to(root / "profiles")
        except ValueError:
            continue
        if len(rel.parts) == 2 and rel.parts[1] == "model-routing.sqlite3":
            return f"profile:{rel.parts[0]}"
    for root in roots:
        if resolved == root / "model-routing.sqlite3":
            return "default"
    return None


def aurora_routing_config(path) -> tuple[str, str, str] | None:
    """``(cp_url, token, namespace)`` when the control-plane routing store serves ``path``, else None."""
    from hermes_cli.aurora_pytest_guard import (
        env_files_allowed_under_pytest,
        is_live_control_plane_url,
        pytest_live_aurora_blocked,
    )

    path = Path(path)
    explicit = os.environ.get("HERMES_AURORA_MODEL_ROUTING", "").strip().lower()  # health: allow HX002 -- routing store cutover flag
    if explicit in _FALSY:
        return None
    force = explicit in _TRUTHY or (
        os.environ.get("HERMES_AURORA_STORES_FORCE", "").strip().lower() in _TRUTHY  # health: allow HX002 -- stores force override
    )
    namespace = _live_namespace(path)
    if namespace is None and not force:
        return None
    namespace = os.environ.get("HERMES_AURORA_STORE_NAMESPACE", "").strip() or namespace or "default"  # health: allow HX002 -- namespace override

    blocked = pytest_live_aurora_blocked()
    raw_home = os.environ.get("HERMES_HOME", "").strip()
    default_home = Path.home() / ".hermes"  # health: allow HX001 -- root holding .env and aurora-cp.env
    hermes_home = Path(raw_home or default_home).expanduser()
    # A named-profile launch keeps the fleet's Aurora settings in the root beside ``profiles/``: read the
    # profile's own files first, then the root's, so the profile can override but never silently loses Aurora.
    env_dirs = [hermes_home]
    process_root = _hermes_roots()[0]
    if process_root != hermes_home.resolve():
        env_dirs.append(process_root)
    sources: list = [os.environ]
    for env_dir in env_dirs:
        if blocked and not env_files_allowed_under_pytest(str(env_dir) if raw_home else "", default_home):
            continue
        sources.append(_read_env_file(env_dir / ".env"))
        sources.append(_read_env_file(env_dir / "aurora-cp.env"))

    def first(*keys: str) -> str:
        for src in sources:
            for k in keys:
                val = str(src.get(k) or "").strip()
                if val:
                    return val
        return ""

    if not force and first("HERMES_AURORA_PRIMARY", "HERMES_AURORA_STORES").lower() not in _TRUTHY:
        return None
    cp_url = (first("HERMES_AURORA_CP_URL", "HERMES_CONTROL_PLANE_URL") or _DEFAULT_CP_URL).rstrip("/")
    if blocked and not force and is_live_control_plane_url(cp_url):
        return None
    token = first("HERMES_AURORA_CP_TOKEN", "HERMES_CP_API_TOKEN", "HERMES_CONTROL_PLANE_TOKEN")
    return cp_url, token, namespace


class RoutingStoreError(RuntimeError):
    """The control-plane routing store answered with an HTTP error (``status`` 0 = transport failure)."""

    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(detail or f"HTTP {status}")


def _cp_post(cfg: tuple[str, str, str], endpoint: str, payload: dict) -> dict:
    from hermes_cli.aurora_pytest_guard import is_live_control_plane_url, pytest_live_aurora_blocked

    base_url, token, _ = cfg
    if pytest_live_aurora_blocked() and is_live_control_plane_url(base_url):
        raise RoutingStoreError(0, f"Refusing live Aurora Control Plane call ({base_url}{endpoint}) inside pytest")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base_url}/v1/stores/model-routing/{endpoint}",
                                 data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_CP_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = str(json.loads(exc.read().decode("utf-8")).get("detail", ""))
        except (OSError, UnicodeDecodeError, ValueError, AttributeError):
            detail = str(exc)
        raise RoutingStoreError(exc.code, detail) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RoutingStoreError(0, f"model-routing store unreachable: {exc}") from exc


class RoutingState:
    def __init__(self, path):
        self.path = Path(path)
        self._aurora = aurora_routing_config(self.path)
        if self._aurora is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def uses_control_plane(self) -> bool:
        return self._aurora is not None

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

    def _allocate_cp(self, session, parent, level, candidates, version, excluded, prepare):
        """Same contract as the SQLite path: the CP plans (dry run), ``prepare`` runs, then the plan commits
        under optimistic concurrency, re-planned when another process won the race for this lineage."""
        from agent.class_routing.policy import ModelRoutingError

        cfg = self._aurora
        assert cfg is not None
        namespace = cfg[2]
        excluded = {tuple(pair) for pair in excluded}
        self._require_sticky_eligible(self.peek(session, level), candidates, excluded)
        plan_body = {"namespace": namespace, "session_id": session, "parent_session_id": parent, "level": level,
                     "candidates": list(candidates), "version": version,
                     "excluded": [list(pair) for pair in excluded], "dry_run": True}
        for _ in range(_COMMIT_RETRIES):
            try:
                plan = _cp_post(cfg, "allocate", plan_body)
            except RoutingStoreError as exc:
                if exc.status in (409, 422):
                    raise ModelRoutingError(exc.detail) from exc
                raise
            # The CP planner silently replaces an ineligible, non-excluded sticky route (also for a new child
            # of a lineage whose alias does not exist yet, which the peek above cannot see). SQLite refuses; so
            # check the route this plan would replace, on every (re-)plan, before prepare() or commit.
            self._require_sticky_eligible(plan.get("prev_metadata"), candidates, excluded)
            metadata = plan["metadata"]
            if prepare is not None:
                prepare(metadata)
            if not plan.get("changed"):
                return metadata
            try:
                _cp_post(cfg, "commit", {
                    "namespace": namespace, "session_id": session, "parent_session_id": parent,
                    "root": plan["root"], "level": level, "metadata": metadata, "pool": plan.get("pool"),
                    "expected_position": plan.get("expected_position"), "new_position": plan.get("new_position"),
                    "fence": plan.get("fence"), "had_existing_route": bool(plan.get("had_existing_route")),
                    "prev_metadata": plan.get("prev_metadata")})
                return metadata
            except RoutingStoreError as exc:
                if exc.status == 409:
                    continue  # another process committed this lineage/class or pool first: re-plan
                if exc.status == 422:
                    raise ModelRoutingError(exc.detail) from exc
                raise
        raise ModelRoutingError("Model routing commit conflict after retries")

    @staticmethod
    def _require_sticky_eligible(previous, candidates, excluded) -> None:
        from agent.class_routing.policy import ModelRoutingError

        if previous is None:
            return
        identity = previous["selected_provider"], previous["selected_model"]
        allowed = any((r["provider"], r["model"]) == identity and r["billing"] == previous["billing_group"]
                      for r in candidates)
        if identity not in excluded and not allowed:
            raise ModelRoutingError("Sticky route is no longer eligible; explicit failure selection required")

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
