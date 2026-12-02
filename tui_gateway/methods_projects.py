"""Projects RPC surface: per-profile multi-folder workspaces, repo discovery, sidebar tree.
Bodies are rebound onto server.py's globals at install (method_ctx.bind_module)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .method_ctx import HandlerRegistry, bind_module

if TYPE_CHECKING:
    from hermes_cli.session_listing import AutomatedSourcePolicy

_registry = HandlerRegistry()
method = _registry.method


# JSON-RPC error codes: generic failure / id resolved to nothing / invalid argument.
_E_PROJECTS, _E_NO_PROJECT, _E_PROJECT_ARG = 5061, 5062, 5063


class _NoProject(Exception):
    """Raised inside a projects handler when ``params['id']`` resolves to None."""


def _projects_payload(conn) -> dict:
    from hermes_cli import projects_db as pdb
    return {
        "projects": [p.to_dict() for p in pdb.list_projects(conn, include_archived=True)],
        "active_id": pdb.get_active_id(conn)}


def _projects_method(name: str):
    """Register a projects RPC, injecting (pdb, conn) and unifying error mapping; profile-scoped
    so app-global remote mode reads that profile's ``projects.db``."""
    def decorator(fn):
        @method(name)
        @_registry.profile_scoped
        def handler(rid, params: dict) -> dict:
            try:
                from hermes_cli import projects_db as pdb
                with pdb.connect_closing() as conn:
                    return fn(rid, params, pdb, conn)
            except _NoProject:
                return _err(rid, _E_NO_PROJECT, "no such project")
            except ValueError as e:
                return _err(rid, _E_PROJECT_ARG, str(e))
            except Exception as e:
                return _err(rid, _E_PROJECTS, str(e))
        return handler
    return decorator


def _require_project(pdb, conn, params: dict):
    """The project named by ``params['id']`` (or raise ``_NoProject``)."""
    proj = pdb.get_project(conn, str(params.get("id") or ""))
    if proj is None:
        raise _NoProject
    return proj


def _pick(params: dict, *keys: str) -> dict:
    return {k: params.get(k) for k in keys}


def _register_project_mutator(suffix: str, fn_name: str, takes_path: bool, kwargs_of) -> None:
    """``projects.<suffix>``: resolve ``params['id']`` (5062 when missing), call
    ``pdb.<fn_name>(conn, id[, path], **kwargs_of(params))``, answer with the refreshed project."""
    @_projects_method(f"projects.{suffix}")
    def _(rid, params, pdb, conn) -> dict:
        proj = _require_project(pdb, conn, params)
        args = (str(params.get("path") or ""),) if takes_path else ()
        getattr(pdb, fn_name)(conn, proj.id, *args, **kwargs_of(params))
        return _ok(rid, {"project": pdb.get_project(conn, proj.id).to_dict()})


_register_project_mutator(
    "update", "update_project", False,
    lambda p: _pick(p, "name", "description", "icon", "color", "board_slug"))
_register_project_mutator(
    "add_folder", "add_folder", True,
    lambda p: {"label": p.get("label"), "is_primary": bool(p.get("is_primary"))})
_register_project_mutator("remove_folder", "remove_folder", True, lambda p: {})
_register_project_mutator("set_primary", "set_primary", True, lambda p: {})


@_projects_method("projects.list")
def _(rid, params, pdb, conn) -> dict:
    return _ok(rid, _projects_payload(conn))


@_projects_method("projects.get")
def _(rid, params, pdb, conn) -> dict:
    return _ok(rid, {"project": _require_project(pdb, conn, params).to_dict()})


@_projects_method("projects.create")
def _(rid, params, pdb, conn) -> dict:
    pid = pdb.create_project(
        conn, name=str(params.get("name") or ""), folders=params.get("folders") or [],
        **_pick(params, "slug", "primary_path", "description", "icon", "color", "board_slug"))
    if params.get("use"):
        pdb.set_active(conn, pid)
    from hermes_cli.observability.shared_metrics_signals import record_feature_used
    record_feature_used("projects")
    proj = pdb.get_project(conn, pid)
    return _ok(rid, {"project": proj.to_dict() if proj else None})


@_projects_method("projects.archive")
def _(rid, params, pdb, conn) -> dict:
    proj = _require_project(pdb, conn, params)
    (pdb.restore_project if params.get("restore") else pdb.archive_project)(conn, proj.id)
    return _ok(rid, _projects_payload(conn))


@_projects_method("projects.delete")
def _(rid, params, pdb, conn) -> dict:
    pdb.delete_project(conn, _require_project(pdb, conn, params).id)
    return _ok(rid, _projects_payload(conn))


@_projects_method("projects.set_active")
def _(rid, params, pdb, conn) -> dict:
    pdb.set_active(conn, _require_project(pdb, conn, params).id if params.get("id") else None)
    return _ok(rid, {"active_id": pdb.get_active_id(conn)})


@_projects_method("projects.for_cwd")
def _(rid, params, pdb, conn) -> dict:
    cwd = _completion_cwd(
        {"cwd": str(params.get("cwd") or "").strip()} if params.get("cwd") else {})
    proj = pdb.project_for_path(conn, cwd)
    return _ok(rid, {
        "project": proj.to_dict() if proj else None, "cwd": cwd,
        "branch": git_probe.branch(cwd)})


def _non_workspace_dirs() -> set[str]:
    """Never-a-workspace dirs: ``/``, the user's home, the dir homes live in, plus both POSIX
    spellings on every host (remote shells hand back Linux paths; promoting one mints a
    catch-all project)."""
    home = os.path.realpath(os.path.expanduser("~"))
    candidates = (os.sep, home, os.path.dirname(home), "/home", "/Users")
    return {os.path.normcase(os.path.realpath(path)) for path in candidates if path}


# ``realpath`` is one ``lstat`` per path component, and each releases the GIL. A tree build resolves
# every session cwd several times; with overlapping builds that was 65% of a Desktop backend's GIL
# handoffs (a third of its CPU, spent in the kernel). The key is the path string alone: a re-pointed
# symlink anywhere in its chain, or a path that appears later, is seen after the TTL.
_CANONICAL_TTL_S = 30.0
_CANONICAL_MAX = 20000
_canonical_memo: dict[str, tuple[float, str]] = {}


def _resolve_workspace_path(path: str) -> str:
    """The uncached resolution: for answers that are stored or that seed another cache."""
    return os.path.normcase(os.path.realpath(path)) if path else ""


def _canonical_workspace_path(path: str) -> str:
    """Resolve local aliases before policy checks and project/repo/lane keying."""
    if not path:
        return ""
    now = time.monotonic()
    hit = _canonical_memo.get(path)
    if hit is not None and now < hit[0]:
        return hit[1]
    real = os.path.normcase(os.path.realpath(path))
    if len(_canonical_memo) >= _CANONICAL_MAX:
        _canonical_memo.clear()
    _canonical_memo[path] = (now + _CANONICAL_TTL_S, real)
    return real


# The policy's resolved roots, kept while every input they are derived from is unchanged. One tree
# build asks about thousands of paths; resolving ~20 roots (and globbing the profiles dir) for each
# was most of a build's realpath calls. The TTL bounds what the key cannot see: a root whose symlink
# target is re-pointed in place.
_NON_WORKSPACE_TTL_S = 30.0
_non_workspace_memo: tuple | None = None  # (key, monotonic expiry, exact dirs, prefix roots)


def _non_workspace_policy() -> tuple[frozenset, tuple]:
    """``(exact dirs, internal/temp roots)``, both canonical."""
    global _non_workspace_memo
    import tempfile
    from pathlib import Path
    from hermes_constants import get_hermes_home, _get_platform_default_hermes_home
    default_home = _get_platform_default_hermes_home()
    profiles = Path(default_home) / "profiles"
    try:
        profiles_stamp = os.stat(profiles).st_mtime_ns  # moves when a profile is added, removed or relinked
    except OSError:
        profiles_stamp = None
    key = (str(get_hermes_home()), str(default_home), os.path.expanduser("~"), tempfile.gettempdir(),
           os.getenv("TMPDIR", ""), profiles_stamp)
    memo = _non_workspace_memo
    now = time.monotonic()
    if memo is not None and memo[0] == key and now < memo[1]:
        return memo[2], memo[3]
    # Resolve sibling profile homes too: a profile can be symlinked outside the base home.
    profile_homes = tuple(str(p) for p in profiles.glob("*"))
    roots = (key[0], key[1], *profile_homes, key[3],
             # no-tmp: ok — classify OS temp roots, not scratch-file creation.
             "/tmp", "/private/tmp", "/var/folders", key[4])
    dirs = frozenset(_non_workspace_dirs())
    prefixes = tuple(sorted({_resolve_workspace_path(p) for p in roots if p}))  # one TTL, not two
    _non_workspace_memo = (key, now + _NON_WORKSPACE_TTL_S, dirs, prefixes)
    return dirs, prefixes


def _is_non_workspace_path(path: str) -> bool:
    """One auto-discovery policy; explicit user-created projects bypass this filter."""
    real = _canonical_workspace_path(path)
    if not real:
        return True
    dirs, roots = _non_workspace_policy()
    if real in dirs:
        return True
    return any(real == root or real.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


def _is_repo_junk(root: str) -> bool:
    """Git roots use the same never-a-workspace policy as non-git session cwds."""
    return _is_non_workspace_path(root)


def _is_session_cwd_junk(cwd: str) -> bool:
    """Internal and temporary cwds stay in Home. A workspace under HERMES_HOME
    requires an explicit user-created project, including prose/data folders."""
    return _is_non_workspace_path(cwd)


def _repo_discovery_policy(raw: dict | None = None) -> dict:
    """Return the effective, profile-local Desktop repository scan policy."""
    from hermes_cli.config import DEFAULT_CONFIG
    defaults = DEFAULT_CONFIG["desktop"]
    source = raw if isinstance(raw, dict) else (_load_cfg().get("desktop") or {})
    if not isinstance(source, dict):
        source = {}

    def _get(short: str, long: str):
        return source.get(short, source.get(long, defaults[long]))

    def _paths(short: str, long: str) -> list[str]:
        values = _get(short, long)
        if not isinstance(values, list):
            return list(defaults[long])
        return [v.strip() for v in values if isinstance(v, str) and v.strip()]
    enabled = _get("enabled", "repo_scan_enabled")
    return {
        "enabled": enabled if isinstance(enabled, bool) else defaults["repo_scan_enabled"],
        "roots": _paths("roots", "repo_scan_roots"),
        "exclude_paths": _paths("exclude_paths", "repo_scan_exclude_paths")}


def _repo_discovery_policy_key(policy: dict) -> str:
    def _paths(values: list[str]) -> list[str]:
        home = os.path.expanduser("~")
        return sorted({
            os.path.normcase(os.path.abspath(os.path.join(home, os.path.expanduser(v))))
            for v in values})
    canonical = {
        "enabled": bool(policy["enabled"]), "roots": _paths(policy["roots"]),
        "exclude_paths": _paths(policy["exclude_paths"])}
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def _repo_discovery_policy_is_default(policy: dict) -> bool:
    from hermes_cli.config import DEFAULT_CONFIG
    return _repo_discovery_policy_key(policy) == _repo_discovery_policy_key(
        _repo_discovery_policy(DEFAULT_CONFIG["desktop"]))


def _scan_discovered_repos_remote(conn, policy: dict) -> bool:
    """Backend-side disk scan of the policy roots into the discovery cache. Best-effort:
    failures log and leave the cache untouched. True only when the scan is authoritative
    (every root walked to completion, cap not hit) — only then is the cache write
    ``replace=True``; a partial/errored scan must MERGE, or a failed refresh blanks the sidebar.

    The desktop's native repo scan only runs on the local filesystem. On a remote gateway connection the
    host must scan its own disk so repos with zero Hermes sessions still appear in the sidebar (#81723).
    Mirrors the desktop's behavior: walk each root (bounded depth), find `.git` directories, record (root,
    label) pairs into the discovery cache.
    See #81723.
    """
    from hermes_cli import projects_db as pdb
    roots = policy.get("roots") or []
    excludes = policy.get("exclude_paths") or []
    pairs: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    authoritative = True

    def _is_excluded(path: str) -> bool:
        return any(
            path == ex or path.startswith(ex.rstrip("/\\") + os.sep) for ex in excludes if ex)
    for root in roots:
        if not os.path.isdir(root):
            # `os.walk` on a missing root yields nothing; an unmounted volume must not wipe.
            authoritative = False
            logger.debug("discover_repos scan root missing, skipping: %s", root)
            continue
        try:
            for dirpath, dirnames, _filenames in os.walk(root):
                if _is_excluded(dirpath):
                    dirnames[:] = []
                elif ".git" in dirnames:  # check BEFORE pruning hidden dirs — `.git` is hidden
                    if dirpath not in seen:
                        seen.add(dirpath)
                        pairs.append((dirpath, os.path.basename(dirpath)))
                    dirnames[:] = []  # don't hunt nested repos inside a repo
                else:
                    dirnames[:] = [
                        d for d in dirnames if not d.startswith(".") and d != "node_modules"]
                if len(pairs) >= 500:
                    break
        except Exception:
            authoritative = False
            logger.debug("discover_repos scan failed for root %s", root, exc_info=True)
        if len(pairs) >= 500:  # cap hit: the walk didn't cover the full roots
            authoritative = False
            break
    if pairs:
        try:
            pdb.record_discovered_repos(
                conn, pairs, replace=authoritative, policy_key=_repo_discovery_policy_key(policy))
        except Exception:
            logger.debug("discover_repos cache write failed", exc_info=True)
            authoritative = False
    return authoritative


def _discover_repos_payload(
    db, *, conn=None, backfill: bool = True, include_cached: bool = True) -> list[dict]:
    """Merge cached filesystem-scanned repos with session-derived roots, junk-filtered, with
    session totals. ``backfill`` persists resolved roots onto session rows — kept OFF the
    per-turn tree path and done only on explicit refresh."""
    repos: dict[str, dict] = {}

    def _agg(root: str) -> dict:
        root = _canonical_workspace_path(root)
        return repos.setdefault(
            root, {"root": root, "label": "", "sessions": 0, "last_active": 0.0})
    # ``db`` is None for a profile whose session store was never initialized (read-only foreign
    # handles never bootstrap it): the scan cache in projects.db is still authoritative.
    from tui_gateway import project_tree_scan
    cwd_rows = project_tree_scan.session_cwds(db) if db is not None else []  # per store commit [daveey]
    # Parallel-warm the per-cwd git probes so a cold first paint doesn't serialize them.
    git_probe.warm_roots(str(r.get("cwd") or "") for r in cwd_rows)
    cwd_to_root: dict[str, str] = {}
    for row in cwd_rows:
        cwd = str(row.get("cwd") or "")
        if _is_non_workspace_path(cwd):
            continue
        root = _resolve_workspace_path(git_probe.common_repo_root(cwd))  # backfilled to the store below
        if not root:
            continue
        cwd_to_root[cwd] = root
        if _is_repo_junk(root):
            continue
        agg = _agg(root)
        agg["sessions"] += int(row.get("sessions") or 0)
        agg["last_active"] = max(agg["last_active"], float(row.get("last_active") or 0))
    # A read-only handle (foreign-profile RPC) must not attempt the persistence write: it would
    # raise and be swallowed here, silently dropping the backfill. That profile's own gateway
    # backfills on its own refreshes.
    if backfill and db is not None and not getattr(db, "read_only", False):
        try:
            db.backfill_repo_roots(cwd_to_root)
        except Exception:
            logger.debug("failed to backfill repo roots", exc_info=True)
    if include_cached:
        # `last_seen` is scan time, not user activity — never fold it into `last_active`.
        try:
            from hermes_cli import projects_db as pdb
            with (contextlib.nullcontext(conn) if conn is not None else pdb.connect_closing()) as c:
                for entry in pdb.list_discovered_repos(c):
                    root = _canonical_workspace_path(str(entry.get("root") or ""))
                    if root and not _is_repo_junk(root):
                        agg = _agg(root)
                        if entry.get("label"):
                            agg["label"] = entry["label"]
        except Exception:
            logger.debug("failed to read discovered repo cache", exc_info=True)
    out = sorted(repos.values(), key=lambda r: r["last_active"], reverse=True)
    for r in out:
        r["label"] = r["label"] or os.path.basename(r["root"].rstrip("/\\")) or r["root"]
    return out


# Not user conversations; subagent/compression children are dropped by include_children=False.
_PROJECT_TREE_EXCLUDED_SOURCES = ["cron", "kanban", "oneshot"]


def _explicit_interactive_sources(automated: AutomatedSourcePolicy | None) -> set[str]:
    return {
        str(s).strip().lower()
        for s in (getattr(automated, "interactive", ()) or ())
        if str(s).strip()
    }


def _project_tree_excluded_sources(automated: AutomatedSourcePolicy | None = None) -> list[str]:
    """The built-in exclusions plus synthetic probe/test/tool sources (unless explicitly
    opted into ``sessions.interactive_sources``) and this store's ``sessions.sidebar_exclude_sources`` [daveey].
    Read under the caller's home scope, so the all-profiles tree applies each profile's own list."""
    from hermes_cli.session_listing import DEFAULT_SYNTHETIC_SIDEBAR_SOURCES, sidebar_excluded_sources
    from hermes_constants import get_hermes_home
    if automated is None:
        automated = _project_tree_automated_sources()
    explicit = _explicit_interactive_sources(automated)
    base = [
        *_PROJECT_TREE_EXCLUDED_SOURCES,
        *(s for s in DEFAULT_SYNTHETIC_SIDEBAR_SOURCES
          if s not in _PROJECT_TREE_EXCLUDED_SOURCES and s not in explicit),
    ]
    extra = sidebar_excluded_sources(get_hermes_home())
    return base + [s for s in extra if s not in base]


def _project_tree_automated_sources() -> AutomatedSourcePolicy:
    """This store's ``sessions.automated_sources`` [daveey] (and ``interactive_sources``), read under the caller's home scope
    like ``_project_tree_excluded_sources`` (the all-profiles tree applies each profile's own)."""
    from hermes_cli.session_listing import automated_session_sources
    from hermes_constants import get_hermes_home
    return automated_session_sources(get_hermes_home())


def _project_tree_row(r: dict, automated_sources: list[str] | None = None) -> dict:
    """Project a SessionDB row to the minimal shape the sidebar renders (grouping fields +
    what ``SidebarSessionRow`` reads), minus the heavy columns. ``automated`` [daveey] marks
    bot/test traffic per ``sessions.automated_sources`` / ``interactive_sources`` (the sidebar hides it by default)."""
    from hermes_cli.session_listing import is_automated_source
    row = {k: r.get(k) for k in (
        "id", "_lineage_root_id", "_lineage_ids", "parent_session_id",
        "_reset_from", "_branched_from", "title", "preview")}
    row.update(
        started_at=r.get("started_at") or 0, ended_at=r.get("ended_at"),
        last_active=r.get("last_active") or r.get("started_at") or 0,
        source=r.get("source"), archived=bool(r.get("archived")),
        **{k: r.get(k) or 0 for k in (
            "message_count", "tool_call_count", "input_tokens", "output_tokens")},
        **{k: r.get(k) for k in ("actual_cost_usd", "estimated_cost_usd", "model")},
        is_active=False, **{k: r.get(k) for k in ("cwd", "git_branch", "git_repo_root")},
        automated=is_automated_source(r.get("source"), automated_sources or [], created_source=r.get("created_source")),
        # [daveey] The stored outcome + mute, as list_sessions_rich stamped them on the list rows. Without them a
        # tree row painted green from idleness while the list row painted amber (`unresolved`), and the sidebar
        # stripe flapped done<->attention on every refresh depending on which source wrote last.
        outcome=r.get("outcome"), muted=bool(r.get("muted")),
        is_internal_child=bool(r.get("is_internal_child")))
    return row


def _annotate_tree_activity(sessions: list[dict]) -> list[dict]:
    """[daveey] Stamp the same activity fields the session lists carry (``kanban_active`` /
    ``kanban_blocked``, ``goal_active``, ``cron_active``, ``background_active``, ``turn_live``, ``review_wait``) on tree rows.
    In project mode an older session's ONLY loaded row is this one (it's past the recents
    page), so without them the sidebar painted it done (green) while its /goal, cards or
    background jobs were still in flight. ``build_tree`` passes these dicts through by
    reference, so previews and hydrated lanes both carry the stamps. Never raises."""
    try:
        from hermes_cli.cron_session_activity import annotate_cron_activity
        from hermes_cli.goal_session_activity import annotate_goal_activity
        from hermes_cli.kanban_session_activity import annotate_kanban_activity
        from hermes_cli.process_session_activity import annotate_background_activity
        from hermes_cli.review_session_activity import annotate_review_wait
        from hermes_cli.subagent_session_activity import annotate_subagent_activity
        from hermes_cli.turn_session_activity import annotate_turn_activity
        annotate_subagent_activity(sessions)
        annotate_review_wait(annotate_turn_activity(annotate_background_activity(annotate_cron_activity(
            annotate_goal_activity(annotate_kanban_activity(sessions, display=True))))))
    except Exception:  # the tree must render without them
        pass
    return sessions


def project_tree_rows_key(session_limit: int) -> tuple:
    """[daveey] Everything besides ``state.db`` that ``project_tree_rows`` reads (this store's config), so a caller
    can keep its answer keyed on the store's commits plus this. Read under the caller's home scope."""
    from hermes_cli.session_listing import automated_policy_key

    automated = _project_tree_automated_sources()
    # automated_policy_key, not tuple(policy): the policy's ``.interactive`` (interactive_sources) is not a list item.
    return ("project_tree_rows", session_limit, tuple(_project_tree_excluded_sources(automated)),
            automated_policy_key(automated))


def project_tree_rows(db, session_limit: int) -> list[dict]:
    """[daveey] The tree's session rows before activity annotation: a pure projection of ``db`` and
    ``project_tree_rows_key``. Fresh dicts the caller may stamp."""
    from hermes_cli.session_listing import is_synthetic_sidebar_source

    automated = _project_tree_automated_sources()
    explicit = _explicit_interactive_sources(automated)
    # compact_rows: selecting the system-prompt blob only to drop it costs tens of MB of reads.
    rows = db.list_sessions_rich(
        limit=session_limit, offset=0, order_by_last_active=True, min_message_count=1,
        include_children=False, exclude_sources=_project_tree_excluded_sources(automated),
        include_archived=False, compact_rows=True)
    return [
        _project_tree_row(r, automated)
        for r in rows
        if not is_synthetic_sidebar_source(r.get("source"))
        or str(r.get("source") or "").strip().lower() in explicit
    ]


def _project_tree_inputs(
    db, session_limit: int, *, include_discovered: bool, rows: list[dict] | None = None
) -> tuple[list[dict], list[dict], list[dict], str | None]:
    """Gather (sessions, projects, discovered_repos, active_id) for build_tree.
    ``include_discovered`` is the zero-session-repo overview tier; drill-in skips it (and
    the distinct-cwd scan + git probes) on that per-turn path. ``rows`` [daveey]: this store's
    ``project_tree_rows`` when the caller already holds them (then ``db`` is only read for discovery)."""
    if rows is None:
        # [daveey] Kept until the store commits, like the all-profiles HTTP tree (tui_gateway/project_tree_scan.py).
        from tui_gateway import project_tree_scan
        rows = project_tree_scan.read(db, project_tree_rows_key(session_limit),
                                      lambda: project_tree_rows(db, session_limit))
    sessions = _annotate_tree_activity(rows)
    # Parallel-warm the git cache so build_tree's resolver doesn't cold-probe each cwd in turn.
    git_probe.warm_roots(s["cwd"] for s in sessions if s.get("cwd"))
    from hermes_cli import projects_db as pdb
    policy = _repo_discovery_policy()
    policy_key = _repo_discovery_policy_key(policy)
    with pdb.connect_closing() as conn:
        if include_discovered:
            pdb.reconcile_discovered_repos_policy(
                conn, policy_key, preserve_unversioned=_repo_discovery_policy_is_default(policy))
        projects = [p.to_dict() for p in pdb.list_projects(conn)]
        active_id = pdb.get_active_id(conn)
        # backfill stays off the hot tree path — grouping uses the live resolver.
        discovered = []
        if include_discovered:
            discovered = _discover_repos_payload(
                db, conn=conn, backfill=False, include_cached=policy["enabled"])
    return sessions, projects, discovered, active_id


# Per-build memo for `_dir_exists_cached`; cleared by every `_build_project_tree`.
_DIR_EXISTS_CACHE: dict[str, bool] = {}


def _dir_exists_cached(path: str) -> bool:
    """``os.path.isdir`` memoized per build — ``build_tree`` asks per SESSION, not per path."""
    hit = _DIR_EXISTS_CACHE.get(path)
    if hit is None:
        hit = _DIR_EXISTS_CACHE[path] = os.path.isdir(path)
    return hit


def _project_tree_from_inputs(
    db, *, preview_limit: int, hydrate: bool, session_limit: int, include_discovered: bool, builder,
    rows: list[dict] | None = None,
) -> tuple[dict, str | None]:
    """Gather normalized inputs once for canonical rendering or detached capture."""
    _DIR_EXISTS_CACHE.clear()
    sessions, projects, discovered, active_id = _project_tree_inputs(
        db, session_limit, include_discovered=include_discovered, rows=rows)
    # Normalize copies, not persisted rows: aliases must share ownership and lane identities.
    def paths(row: dict, *keys: str) -> dict:
        return {**row, **{k: _canonical_workspace_path(str(row.get(k) or "")) for k in keys}}
    sessions = [paths(s, "cwd", "git_repo_root") for s in sessions]
    projects = [{**p, "folders": [paths(f, "path") for f in p.get("folders") or []]}
                for p in projects]
    discovered = [paths(r, "root") for r in discovered]

    def resolve(path: str):
        info = git_probe.resolve(path)
        return paths(info, "repo_root", "worktree_root") if info else None
    # build_tree also resolves declared project folders and discovered roots — warm them too.
    git_probe.warm_roots(
        [str(f.get("path") or "") for p in projects for f in (p.get("folders") or [])]
        + [str(r.get("root") or "") for r in discovered])
    tree = builder(
        projects, sessions, discovered, resolve, preview_limit=preview_limit,
        hydrate=hydrate, is_junk_root=_is_repo_junk, is_junk_cwd=_is_session_cwd_junk,
        exists=_dir_exists_cached)
    return tree, active_id


def _build_project_tree(db, *, preview_limit: int, hydrate: bool, session_limit: int, include_discovered: bool,
                        rows: list[dict] | None = None):
    """Legacy builder; keep the direct caller contract and one canonical render. ``rows``: see
    ``_project_tree_inputs``."""
    from tui_gateway import project_tree
    return _project_tree_from_inputs(db, preview_limit=preview_limit, hydrate=hydrate,
        session_limit=session_limit, include_discovered=include_discovered, builder=project_tree.build_tree,
        rows=rows)


def _capture_project_tree(db, *, preview_limit: int, hydrate: bool, session_limit: int, include_discovered: bool):
    """Owner-worker capture using exactly the legacy normalization/probe closure."""
    from tui_gateway import project_tree_capture
    return _project_tree_from_inputs(db, preview_limit=preview_limit, hydrate=hydrate,
        session_limit=session_limit, include_discovered=include_discovered, builder=project_tree_capture.capture)


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
