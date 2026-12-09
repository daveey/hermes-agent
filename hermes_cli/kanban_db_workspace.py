"""Kanban helpers; local persistence and dispatch are retired in favor of Aurora."""

from __future__ import annotations

from typing import Any

import os
import hashlib
import shutil

import subprocess

import time

import unicodedata

from pathlib import Path

from typing import Optional

from typing import TYPE_CHECKING

import contextlib

from hermes_cli.worktree_ops import release_lsp_clients

from utils.git import run_git

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task

def _path_key(path: Path | str | None) -> str:
    """Unicode-form-insensitive identity for a filesystem path.

    macOS hands back DECOMPOSED path strings (NFD: ``o`` + U+0308) for names the
    user typed in composed form (NFC: ``ö``) — a OneDrive/FileProvider path like
    ``OneDrive-Persönlich`` round-trips through ``git rev-parse --show-toplevel``
    as NFD while the DB row holds NFC. Raw ``Path`` equality then reports a real
    repo root as "not a repo" purely on Unicode form, so every path identity
    check here goes through this key.
    """
    return unicodedata.normalize("NFC", str(path)) if path is not None else ""

def _git(repo_root: Path, *args: str, timeout: int) -> subprocess.CompletedProcess:
    """``git -C repo_root args``; never raises on a non-zero exit.

    :func:`noninteractive_repo_git_env` (GHSA-7x36-8jrh-v4pw): the dispatcher runs ``worktree add``
    unattended, which executes the repo's hooks, ``core.fsmonitor`` and smudge filters.
    """
    from hermes_cli._subprocess_compat import FILTER_DISCOVERY_FAILED, noninteractive_repo_git_env
    env = noninteractive_repo_git_env(repo_root)
    if env is None:
        return subprocess.CompletedProcess(["git", "-C", str(repo_root), *args], 1, "", FILTER_DISCOVERY_FAILED)
    return run_git(["-C", str(repo_root), *args], cwd=None, env=env, timeout=timeout)

def _has_active_children(conn: Any, task_id: str) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _is_terminal_task(conn: Any, task_id: str) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _conn_uses_path(conn: Any, task_id: str, key: str, *, exclude_task_id: bool=True) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _sibling_board_db_files(conn: Any) -> list[Path]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _other_board_uses_path(db_file: Path, task_id: str, key: str) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _workspace_in_use_by_other(conn: Any, task_id: str, path: Path | str) -> Optional[str]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _defer_shared_workspace_cleanup(conn: Any, task_id: str, path: Path | str) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _defer_shared_worktree_cleanup(conn: Any, task_id: str, path: Path | str) -> bool:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _lexical_path(path: Path | str) -> Path:
    """Absolute, ``..``-collapsed, NFC form of *path* WITHOUT following symlinks."""
    return Path(_path_key(os.path.abspath(path)))

def _managed_scratch_path_info(p: Path) -> tuple[bool, Optional[str]]:
    """Return whether *p* is managed scratch storage and the matching board.

    *p* must be strictly below a managed root both after resolving symlinks
    AND lexically (as spelled, without resolving). Resolved containment alone
    is not enough: when a root is itself a symlink to a broad directory
    (relocated storage, or a planted link), every path inside the link target
    would resolve "under" the root, so a scratch task naming such a path
    directly would get it rmtree'd. Tasks created through the root are spelled
    through it, so the lexical check keeps them managed. A root's lexical form
    is accepted both as configured and with its anchor (kanban home, or the
    override's parent) resolved, so a process spelling a symlinked home by its
    real path still matches; the managed ``kanban/.../workspaces`` components
    themselves are never resolved for the lexical check.
    """
    try:
        p_abs = p.resolve(strict=False)
    except OSError:
        return False, None
    p_lex = _lexical_path(p)
    # (resolved root, lexical spellings of the root, board)
    roots: list[tuple[Path, tuple[Path, ...], Optional[str]]] = []

    def _add_root(
        anchor: Path, anchor_real: Path, parts: tuple[str, ...], board: Optional[str]
    ) -> None:
        root = anchor.joinpath(*parts)
        with contextlib.suppress(OSError):
            roots.append((
                root.resolve(strict=False),
                (_lexical_path(root), _lexical_path(anchor_real.joinpath(*parts))),
                board,
            ))

    override = os.environ.get("HERMES_KANBAN_WORKSPACES_ROOT", "").strip()
    if override:
        override_root = Path(override).expanduser()
        with contextlib.suppress(OSError):
            override_parent = override_root.parent
            _add_root(
                override_parent,
                override_parent.resolve(strict=False),
                (override_root.name,),
                None,
            )
    try:
        home = _kb.kanban_home()
        # Resolve the shared anchor once, not once per board root.
        home_real = home.resolve(strict=False)
    except OSError:
        home = None
    if home is not None:
        _add_root(home, home_real, ("kanban", "workspaces"), _kb.DEFAULT_BOARD)
        entries: list[Path] = []
        with contextlib.suppress(OSError):
            entries = list((home / "kanban" / "boards").resolve(strict=False).iterdir())
        for entry in entries:
            with contextlib.suppress(OSError):
                if entry.is_dir():
                    _add_root(
                        home, home_real, ("kanban", "boards", entry.name, "workspaces"), entry.name
                    )
    for root, lexical_roots, board in roots:
        if p_abs == root:
            continue
        try:
            if p_abs.is_relative_to(root) and any(
                p_lex != lex and p_lex.is_relative_to(lex) for lex in lexical_roots
            ):
                return True, board
        except ValueError:
            continue
    return False, None

def _scratch_workspace(conn: Any, task_id: str) -> Optional[Path]:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _is_managed_scratch_path(p: Path) -> bool:
    """True iff *p* is a STRICT descendant of a kanban-managed ``workspaces/``
    root (``HERMES_KANBAN_WORKSPACES_ROOT``, ``<kanban_home>/kanban/workspaces``,
    or ``<kanban_home>/kanban/boards/<slug>/workspaces``). A path equal to a
    root is not managed (deleting it would wipe every task's scratch dir);
    ``<kanban_home>/kanban``, ``.../logs`` and ``.../boards/<slug>`` hold
    Hermes' own DB and metadata. :func:`_cleanup_workspace` refuses
    ``rmtree`` outside managed storage — a board ``default_workdir`` on a real
    source tree paired with ``workspace_kind='scratch'`` would otherwise make
    task completion delete user data.

    See #28818.
    """
    return _managed_scratch_path_info(p)[0]

def _cleanup_workspace(conn: Any, task_id: str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cleanup_worktree_workspace(
    task_id: str, path: str, branch_name: Optional[str] = None
) -> None:
    """Remove a finished task's linked git worktree when it holds no work.
    Mirrors the CLI startup pruner (``cli._prune_stale_worktrees``): removal
    requires a clean tree AND every commit reachable from a remote-tracking
    ref; any doubt (dirty, unpushed, unresolvable repo, failing git) preserves
    it. The auto-generated ``wt/<task-id>`` branch is deleted with it; custom
    branches are kept. Best-effort."""
    try:
        from hermes_cli.worktree_ops import _worktree_has_unpushed_commits, _worktree_is_dirty
    except Exception:
        return  # CLI safety predicates unavailable — preserve
    try:
        wp = Path(path).expanduser()
        if not wp.is_dir():
            return
        common = _git_common_dir(wp)
        if common is None or common.name != ".git":
            return  # not a linked worktree of a normal repo — never guess
        repo_root = common.parent
        if _path_key(wp.resolve(strict=False)) == _path_key(repo_root.resolve(strict=False)):
            return  # never remove the main checkout
        if _worktree_is_dirty(str(wp), str(repo_root)) or _worktree_has_unpushed_commits(str(wp)):
            _kb._log.info(
                "Preserving worktree for task %s: dirty or unpushed work at %s",
                task_id, wp,
            )
            return
        # Windows cannot delete a directory while this process has its current
        # directory inside it. Completed workers normally run from their own
        # linked worktree, so move this process back to the main checkout
        # before asking Git to remove the worktree.
        worktree_path = wp.resolve(strict=False)
        try:
            cwd = Path.cwd().resolve(strict=False)
        except OSError:
            # cwd was already deleted (a scratch-kind child's own workspace is
            # rmtree'd before this deferred parent cleanup runs, #33774). A
            # dead cwd cannot hold the worktree open, so leaving it is safe.
            cwd = None
        if cwd is None or cwd == worktree_path or cwd.is_relative_to(worktree_path):
            try:
                os.chdir(repo_root)
            except OSError as exc:
                _kb._log.warning(
                    "Preserving worktree for task %s: cannot leave %s for %s: %s",
                    task_id, cwd or "<deleted cwd>", repo_root, exc,
                )
                return
        # No --force: git's own dirty guard re-verifies at removal time, so if
        # the tree became dirty since our check (TOCTOU) removal fails safe.
        release_lsp_clients(str(worktree_path))
        result = _git(repo_root, "worktree", "remove", str(wp), timeout=60)
        if result.returncode != 0:
            # Windows can retain a directory handle briefly after cwd changes.
            # Retry once without --force; Git still enforces its dirty guard.
            time.sleep(0.1)
            result = _git(repo_root, "worktree", "remove", str(wp), timeout=60)
        if result.returncode != 0:
            _kb._log.warning(
                "git worktree remove failed for task %s at %s: %s",
                task_id, wp, (result.stderr or result.stdout or "").strip(),
            )
            return
        _kb._log.debug("Removed worktree workspace: %s", wp)
        branch = (branch_name or "").strip() or f"wt/{task_id}"
        if branch.startswith("wt/"):
            _git(repo_root, "branch", "-D", branch, timeout=30)
    except Exception:
        pass  # best-effort — never block completion

def _try_cleanup_parent_workspaces(conn: Any, task_id: str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _cleanup_worker_tmux(conn: Any, task_id: str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

_SCRATCH_TIP_SENTINEL_NAME = ".scratch_tip_shown"

def _scratch_tip_sentinel_path() -> Path:
    """Path to the per-install scratch-workspace-tip sentinel file."""
    return _kb.kanban_home() / _SCRATCH_TIP_SENTINEL_NAME

def _scratch_tip_shown() -> bool:
    """True iff the scratch-workspace tip was already emitted on this install.
    Best-effort — any error re-emits, the safer failure mode for a help message."""
    try:
        return _scratch_tip_sentinel_path().exists()
    except OSError:
        return False

def _mark_scratch_tip_shown() -> None:
    """Touch the sentinel so future scratch workspaces stay silent. Best-effort:
    a failure means the tip may appear once more, preferable to crashing dispatch."""
    try:
        path = _scratch_tip_sentinel_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except OSError:
        pass

def _maybe_emit_scratch_tip(conn: Any, task_id: str, workspace_kind: Optional[str]) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def _git_toplevel(path: Path) -> Optional[Path]:
    """Return the git toplevel containing ``path``, or ``None`` if not in a repo."""
    out = _kb._git_out(path, "rev-parse", "--show-toplevel")
    if out is None:
        return None
    try:
        return Path(out).expanduser().resolve()
    except Exception:
        return Path(out).expanduser()

def _git_branch_exists(repo_root: Path, branch_name: str) -> bool:
    try:
        result = _git(repo_root, "show-ref", "--verify", f"refs/heads/{branch_name}", timeout=30)
    except Exception:
        return False
    return result.returncode == 0

def _git_abs_path(path: Path, flag: str) -> Optional[Path]:
    out = _kb._git_out(path, "rev-parse", "--path-format=absolute", flag)
    return Path(out).expanduser().resolve(strict=False) if out else None

def _git_common_dir(path: Path) -> Optional[Path]:
    return _git_abs_path(path, "--git-common-dir")

def _git_current_branch(path: Path) -> Optional[str]:
    return _kb._git_out(path, "branch", "--show-current")

def _is_linked_worktree_checkout(path: Path) -> bool:
    """True when *path* is a linked worktree (git-dir differs from common-dir).

    One ``rev-parse`` call answers both directories.
    """
    out = _kb._git_out(
        path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    )
    lines = out.splitlines() if out else []
    return len(lines) == 2 and (
        Path(lines[0]).resolve(strict=False) != Path(lines[1]).resolve(strict=False)
    )

def _nearest_existing_path(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current

def _repo_root_for_worktree_target(path: Path) -> Optional[Path]:
    current = _nearest_existing_path(path).resolve(strict=False)
    while True:
        repo_root = _git_toplevel(current)
        if repo_root is not None:
            return repo_root
        if current == current.parent:
            return None
        current = current.parent

def _ensure_git_worktree(repo_root: Path, target: Path, branch_name: str) -> None:
    """Materialize ``target`` as a linked git worktree under ``repo_root``."""
    target = target.expanduser()
    repo_common = _git_common_dir(repo_root)
    if target.exists() and repo_common is not None and _path_key(_git_common_dir(target)) == _path_key(repo_common):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if _git_branch_exists(repo_root, branch_name):
        args = ["worktree", "add", str(target), branch_name]
    else:
        args = ["worktree", "add", "-b", branch_name, str(target), "HEAD"]
    result = _git(repo_root, *args, timeout=60)
    if result.returncode != 0:
        stderr = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"git worktree add failed for {target} on branch {branch_name}: {stderr}"
        )

def _anchored_worktree(repo_root: Path, task_id: str, branch_name: str) -> tuple[Path, str]:
    """Materialize the canonical ``<repo>/.worktrees/<task-id>`` worktree."""
    target = repo_root / ".worktrees" / task_id
    _ensure_git_worktree(repo_root, target, branch_name)
    return target, branch_name


def _resolve_worktree_target(task: Task, *, board: Optional[str] = None) -> tuple[Path, str]:
    """Resolve + materialize a linked git worktree for ``task``. With no
    ``task.workspace_path`` the anchor is the board's ``default_workdir`` so
    every worktree lands under a board-owned repo (``<repo>/.worktrees/<id>``)
    instead of the dispatcher's incidental CWD (whatever dir the gateway was
    launched from); with no anchor configured we fail loudly rather than guess."""
    branch_name = (task.branch_name or "").strip() or f"wt/{task.id}"
    if not task.workspace_path:
        board_slug = board if board else _kb.get_current_board()
        board_default = (_kb.read_board_metadata(board_slug).get("default_workdir") or "").strip()
        if not board_default:
            raise ValueError(
                f"task {task.id} has workspace_kind=worktree but no workspace_path, "
                f"and board {board_slug!r} has no default_workdir set. Set a board "
                "default workdir (a git repo) or create the task with "
                "--workspace worktree:<absolute-repo-path>."
            )
        anchor = Path(board_default).expanduser()
        if not anchor.is_absolute():
            raise ValueError(
                f"board {board_slug!r} default_workdir {board_default!r} is not "
                "absolute; use an absolute path to a git repo"
            )
        repo_root = _git_toplevel(anchor)
        if repo_root is None:
            raise ValueError(
                f"task {task.id} has workspace_kind=worktree but board "
                f"{board_slug!r} default_workdir {board_default!r} is not inside a git repo"
            )
        return _anchored_worktree(repo_root, task.id, branch_name)

    requested = Path(task.workspace_path).expanduser()
    if not requested.is_absolute():
        raise ValueError(
            f"task {task.id} has non-absolute worktree path "
            f"{task.workspace_path!r}; use an absolute path"
        )
    requested_resolved = requested.resolve(strict=False)

    if requested.exists() and _is_linked_worktree_checkout(requested):
        actual_branch = _git_current_branch(requested)
        if actual_branch == branch_name:
            return requested_resolved, actual_branch
        # The requested path is an existing checkout of a DIFFERENT task's
        # branch (decompose children inherit the root's workspace_path
        # verbatim, so siblings all point here). Reusing it would run this task
        # on the other task's branch — silent cross-task provenance corruption,
        # unsafe under concurrency — so fall back to our own worktree.
        fallback_root = _repo_root_for_worktree_target(requested.parent)
        if fallback_root is not None:
            fallback = fallback_root / ".worktrees" / task.id
            if _path_key(fallback.resolve(strict=False)) != _path_key(requested_resolved):
                _ensure_git_worktree(fallback_root, fallback, branch_name)
                return fallback.resolve(strict=False), branch_name
        # No repo to anchor a fallback on (or the occupied path IS this task's
        # own canonical worktree): keep the legacy reuse rather than fail dispatch.
        return requested_resolved, actual_branch or branch_name

    repo_root = _git_toplevel(requested)
    if repo_root is not None and _path_key(requested_resolved) == _path_key(repo_root):
        return _anchored_worktree(repo_root, task.id, branch_name)

    repo_root = _repo_root_for_worktree_target(requested.parent)
    if repo_root is None:
        raise ValueError(
            f"task {task.id} worktree path {task.workspace_path!r} is not inside a git repo "
            "and does not point at a git repo root"
        )
    _ensure_git_worktree(repo_root, requested, branch_name)
    return requested, branch_name


def _run_start_ref(task_id: str, run_id: str) -> str:
    identity = hashlib.sha256(f"{task_id}\0{run_id}".encode()).hexdigest()
    return f"refs/hermes/run-start/{identity}"


def _checked_workspace_git(path: Path, *args: str) -> str:
    result = _git(path, *args, timeout=60)
    if result.returncode:
        raise RuntimeError(f"workspace git {args[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def record_workspace_run_start(path: Path, task_id: str, run_id: str) -> None:
    """Record a clean run's immutable local checkpoint; dirty starts cannot be reset."""
    ref = _run_start_ref(task_id, run_id)
    if _git(path, "rev-parse", "--verify", ref, timeout=30).returncode == 0:
        return
    if _checked_workspace_git(path, "status", "--porcelain", "--untracked-files=all"):
        return
    head = _checked_workspace_git(path, "rev-parse", "HEAD")
    _checked_workspace_git(path, "update-ref", ref, head, "0" * len(head))


def reset_workspace_to_run_start(path: Path, task_id: str, run_id: str, *, opt_in: bool = False) -> None:
    """Reset tracked work only, retaining a backup ref and refusing published history.

    The caller must have stopped the prior writer. No fetch/ref/read failure
    grants permission, and untracked files are never cleaned.
    """
    if not opt_in:
        raise ValueError("reset-to-run-start requires explicit opt-in")
    if not _is_linked_worktree_checkout(path):
        raise ValueError("retry reset requires a linked task worktree")
    ref = _run_start_ref(task_id, run_id)
    start = _checked_workspace_git(path, "rev-parse", "--verify", f"{ref}^{{commit}}")
    head = _checked_workspace_git(path, "rev-parse", "HEAD")
    _checked_workspace_git(path, "merge-base", "--is-ancestor", start, head)
    # Refresh every configured remote before deciding whether any discarded
    # commit is published. A private backup ref preserves even unpublished work.
    for remote in _checked_workspace_git(path, "remote").splitlines():
        # Explicit heads bypass single-branch refspecs and skipFetchAll. Tags
        # retain the old conservative refusal for locally known publication.
        namespace = hashlib.sha256(remote.encode()).hexdigest()
        _checked_workspace_git(path, "fetch", "--prune", "--no-tags", remote,
                               f"+refs/heads/*:refs/hermes/reset-check/{namespace}/heads/*",
                               f"+refs/tags/*:refs/hermes/reset-check/{namespace}/tags/*")
    commits = _checked_workspace_git(path, "rev-list", f"{start}..{head}").splitlines()
    for commit in commits:
        if _checked_workspace_git(path, "for-each-ref", "--format=%(refname)", f"--contains={commit}", "refs/hermes/reset-check/", "refs/remotes/", "refs/tags/"):
            raise ValueError("refusing reset-to-run-start: a commit is pushed; use a new revert commit")
    _checked_workspace_git(path, "update-ref", f"refs/hermes/retry-backup/{head}", head)
    # --keep also refuses overwriting dirty tracked files, so an explicit reset
    # is never an implicit authorization to discard uncommitted user work.
    _checked_workspace_git(path, "reset", "--keep", start)


def _resolve_worktree_workspace(task: Task, *, board: Optional[str] = None,
                                reset_to_run_start: Optional[str] = None) -> tuple[Path, str]:
    path, branch = _resolve_worktree_target(task, board=board)
    expected = (task.branch_name or "").strip() or f"wt/{task.id}"
    if reset_to_run_start is not None:
        actual_branch = _checked_workspace_git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch != expected or actual_branch != expected:
            raise ValueError("cannot reset another task's worktree branch")
        reset_workspace_to_run_start(path, task.id, reset_to_run_start, opt_in=True)
    run_id = getattr(task, "current_run_id", None)
    if run_id is not None and branch == expected:
        record_workspace_run_start(path, task.id, str(run_id))
    return path, branch


def resolve_workspace(task: Task, *, board: Optional[str] = None,
                      reset_to_run_start: Optional[str] = None) -> Path:
    """Resolve (and create if needed) the workspace for a task.

    ``scratch``: ``<board-root>/workspaces/<id>/`` — path-stable across the
    dispatcher and every profile worker. ``dir``: ``workspace_path``, created
    if missing; MUST be absolute (relative paths would resolve against the
    dispatcher's CWD — confused-deputy traversal). ``worktree``: a linked git
    worktree; a repo-root ``workspace_path`` anchors ``<repo>/.worktrees/<id>``,
    a concrete path is created/reused, none -> the board's ``default_workdir``
    (raises if unset rather than guessing). Persist via ``set_workspace_path``.
    """
    kind = task.workspace_kind or "scratch"
    if kind == "worktree":
        return _resolve_worktree_workspace(task, board=board, reset_to_run_start=reset_to_run_start)[0]
    if reset_to_run_start is not None:
        raise ValueError("reset-to-run-start is supported only for worktree retries")
    if kind == "scratch" and not task.workspace_path:
        p = _kb.workspaces_root(board=board) / task.id
    elif kind == "scratch":
        # Legacy explicit-path scratch tasks get the same absolute-path guard
        # as dir: — same threat model.
        p = Path(task.workspace_path).expanduser()
        if not p.is_absolute():
            raise ValueError(
                f"task {task.id} has non-absolute workspace_path "
                f"{task.workspace_path!r}; workspace paths must be absolute"
            )
    elif kind == "dir":
        if not task.workspace_path:
            raise ValueError(f"task {task.id} has workspace_kind=dir but no workspace_path")
        p = Path(task.workspace_path).expanduser()
        if not p.is_absolute():
            raise ValueError(
                f"task {task.id} has non-absolute workspace_path "
                f"{task.workspace_path!r}; use an absolute path "
                f"(relative paths are ambiguous against the dispatcher's CWD)"
            )
    else:
        raise ValueError(f"unknown workspace_kind: {kind}")
    p.mkdir(parents=True, exist_ok=True)
    return p

def _set_task_column(conn: Any, task_id: str, column: str, value: str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def set_workspace_path(conn: Any, task_id: str, path: Path | str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

def set_branch_name(conn: Any, task_id: str, branch_name: str) -> None:
    raise RuntimeError('Local Kanban storage has been retired; use AuroraKanbanClient or hermes kanban.')

from hermes_cli import kanban_db as _kb
