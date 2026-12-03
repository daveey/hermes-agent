#!/usr/bin/env python3
"""Fail when custom ``[daveey]`` fork invariants or their contract tests are lost.

Upstream realignments (like #5059) can resolve shared-file conflicts toward ``upstream/main`` and
silently drop fork shortcuts, sidebar UI behaviors, Aurora cold-session auth, or shutdown
auto-resume without breaking existing upstream tests. This guard runs in CI (``repo-guards.yml``)
and locally via ``python scripts/check --only fork-invariants``.

Suppress an intentional relocation/removal only with an inline comment ``fork-invariant: ok — <why>``.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUPPRESS_MARKER = "fork-invariant: ok"

# Isolated fork modules and regression tests that must never be silently deleted in a merge.
REQUIRED_FILES: tuple[str, ...] = (
    # Desktop sidebar / filters / plugins (#5064, #5069, #5070, #5074)
    "apps/desktop/electron/api-transport.ts",
    "apps/desktop/electron/api-transport.test.ts",
    "apps/desktop/src/app/chat/sidebar/owner-chats.ts",
    "apps/desktop/src/app/chat/sidebar/owner-chats.test.ts",
    "apps/desktop/src/app/chat/sidebar/use-plugin-session-filters.ts",
    "apps/desktop/src/app/chat/sidebar/filter-menu.tsx",
    "apps/desktop/src/app/chat/sidebar/gateway-device-icon.tsx",
    "apps/desktop/src/app/chat/sidebar/session-row-card-squares.tsx",
    "apps/desktop/src/app/chat/sidebar/session-row-card-timers.tsx",
    "apps/desktop/src/app/chat/sidebar/session-row-stripe.tsx",
    "apps/desktop/src/app/chat/sidebar/session-row-stripe.test.tsx",
    "apps/desktop/src/app/chat/sidebar/session-row.test.tsx",
    "apps/desktop/src/plugins/kanban/external-run.ts",
    "apps/desktop/src/api/plugins.test.ts",
    "apps/desktop/src/lib/chat-messages.tool-calls-text.test.ts",
    "apps/desktop/src/app/chat/sidebar/project-filter.ts",
    "apps/desktop/src/app/chat/sidebar/project-filter.test.ts",
    "apps/desktop/src/sdk/sessions.test.ts",
    "apps/desktop/src/store/archive-hotkey.ts",
    "apps/desktop/src/store/archive-hotkey.test.ts",
    "apps/desktop/src/app/contrib/use-archive-hotkey.ts",
    "apps/desktop/src/store/layout-sidebar-view.test.ts",
    # Desktop fork shortcuts & selected-row shimmer (#5084)
    "apps/desktop/src/app/hooks/fork-session-keybinds.ts",
    "apps/desktop/src/app/hooks/use-keybinds-fork-shortcuts.test.tsx",
    "apps/desktop/src/app/hooks/use-keybinds-step-focused-tile.test.tsx",
    "apps/desktop/src/app/hooks/use-keybinds-toggle-blocked.test.tsx",
    "apps/desktop/src/app/command-palette/move-to-project-page.ts",
    "apps/desktop/src/app/command-palette/move-to-project.test.tsx",
    "apps/desktop/src/store/reload-all.ts",
    "apps/desktop/src/store/reload-all.test.ts",
    "apps/desktop/src/store/session-blocked.ts",
    "apps/desktop/src/store/session-blocked.test.ts",
    "apps/desktop/src/store/session-park-rows.ts",
    "apps/desktop/src/store/session-rename.ts",
    "apps/desktop/src/store/sidebar-visible-order.ts",
    "apps/desktop/src/store/sidebar-visible-order.test.ts",
    # Desktop contributed titlebar tools drag-handle reservation (#5118)
    "apps/desktop/src/components/pane-shell/tree/renderer/panel-titlebar-tools.fork.test.tsx",
    # Backend cold Aurora auth, shutdown auto-resume, class routing (#5064, bdd19b3be18, #5082)
    "tests/gateway/test_aurora_cold_session_mutations.py",
    "tui_gateway/startup_resume.py",
    "tests/tui_gateway/test_startup_resume.py",
    "tests/tui_gateway/test_exit_keeps_turn_marker.py",
    "agent/class_routing/auxiliary.py",
    "tests/agent/test_auxiliary_class_routing.py",
    "tests/agent/test_short_name_suggest.py",
    "tests/gateway/test_session_title_suggest.py",
    "tests/scripts/test_check_fork_invariants.py",
)


@dataclass(frozen=True)
class FileInvariant:
    """Substrings that must remain present (and forbidden needles that must stay absent)."""

    rel_path: str
    feature: str
    required: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()


CONTENT_INVARIANTS: tuple[FileInvariant, ...] = (
    FileInvariant(
        rel_path="apps/desktop/src/store/layout.ts",
        feature="show all project sessions by default ($sidebarShowAllSessions=true)",
        required=("persistentAtom(SIDEBAR_SHOW_ALL_SESSIONS_STORAGE_KEY, true, Codecs.bool)",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/store/layout.ts",
        feature="hide empty projects by default ($sidebarShowEmptyProjects=false)",
        required=("persistentAtom(SIDEBAR_SHOW_EMPTY_PROJECTS_STORAGE_KEY, false, Codecs.bool)",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/api/plugins.ts",
        feature="pluginRest gateway connection/profile/passive/priority scoping",
        required=("connectionId?: string", "profile?: null | string", "passive?: boolean", "priority?: 'foreground'"),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/sdk/sessions.ts",
        feature="host.sessions.rows sidebar atom for plugin sidebar pre-warming",
        required=("rows: $sessions",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/lib/chat-messages/hydration.ts",
        feature="text-encoded [tool_calls] worker transcript hydration",
        required=("export function extractTextEncodedToolCalls(", "resolvedAssistantToolCalls("),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/chat/sidebar/filter-menu.tsx",
        feature="Show empty projects checkbox in sidebar filter menu",
        required=("$sidebarShowEmptyProjects", "setSidebarShowEmptyProjects"),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/chat/sidebar/index.tsx",
        feature="filter empty projects via sidebarProjectsShown",
        required=("sidebarProjectsShown(",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/chat/sidebar/session-row.tsx",
        feature="selected-session shimmer follows isSelected",
        required=('<span aria-hidden="true" className="arc-border arc-row" />', "isSelected &&"),
        forbidden=("showsRunningArc(",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/store/projects.ts",
        feature="Move to project suppresses followActiveSessionCwd auto-navigation",
        required=(
            "export async function withMoveFollowSuppressed<",
            "options?.cwdSource === 'workspace_move'",
            "consumeMoveFollowSuppression(",
        ),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/session/hooks/use-message-stream/gateway-event/session-info.ts",
        feature="session.info forwards cwd_source provenance to followActiveSessionCwd",
        required=("cwdSource: payload.cwd_source",),
    ),
    FileInvariant(
        rel_path="tui_gateway/methods_session.py",
        feature="session.workspace.move stamps cwd_source=workspace_move on session.info",
        required=('"cwd_source": "workspace_move"',),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/lib/keybinds/actions.ts",
        feature="fork shortcut action definitions",
        required=(
            "'session.resume'",
            "'app.reloadAll'",
            "'session.archive'",
            "'session.moveToProject'",
            "'session.nextNeedsYou'",
            "'session.prevNeedsYou'",
            "'session.nextSession'",
            "'session.prevSession'",
            "'session.toggleBlocked'",
            "'session.rename'",
            "'session.newSameGateway'",
        ),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/hooks/use-keybinds.ts",
        feature="buildForkSessionKeybindHandlers registered in useKeybinds",
        required=("buildForkSessionKeybindHandlers",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/contrib/hooks/use-desktop-integrations.ts",
        feature="Cmd+R comboIndex dispatch before reload fallback",
        required=("canonicalizeCombo('mod+r')", "runBuiltinAction"),
    ),
    FileInvariant(
        rel_path="apps/desktop/electron/main.ts",
        feature="Electron forceReload moved to Alt+Shift+CommandOrControl+R",
        required=("{ role: 'forceReload', accelerator: 'Alt+Shift+CommandOrControl+R' }",),
    ),
    FileInvariant(
        rel_path="apps/desktop/electron/api-transport.ts",
        feature="Electron HTTP gzip/deflate decoding",
        required=("'gzip'", "'deflate'"),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/chat/sidebar/owner-chats.ts",
        feature="kanban_owner_* partitioning out of Pinned sidebar",
        required=("kanban_owner_",),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/app/shell/titlebar-controls.tsx",
        feature="contributed titlebar tools cluster marker and chrome-change trigger (#5118)",
        required=('data-titlebar-cluster="tools"', "paneToolsKey", "span?: number"),
    ),
    FileInvariant(
        rel_path="apps/desktop/src/components/pane-shell/tree/renderer/panel-titlebar.ts",
        feature="pane drag handle stops short of contributed titlebar tools (#5118)",
        required=('[data-titlebar-cluster="tools"]',),
    ),
    FileInvariant(
        rel_path="gateway/session_mutations.py",
        feature="Aurora cold-session metadata/delete control authorization",
        required=("def _authorize_aurora_cold_control(", "_authorize_aurora_cold_control(authority"),
    ),
    FileInvariant(
        rel_path="tui_gateway/session_reaper.py",
        feature="preserve turn marker across backend shutdown (_exit_keeps_turn_marker)",
        required=('session["_exit_keeps_turn_marker"] = True',),
    ),
    FileInvariant(
        rel_path="hermes_cli/web_server_app.py",
        feature="startup resume sweep started in standalone lifespan",
        required=("start_startup_resume_sweep",),
    ),
    FileInvariant(
        rel_path="agent/auxiliary_client.py",
        feature="class:* auxiliary routing wired in auxiliary_client",
        required=("from agent.class_routing.auxiliary import",),
    ),
    FileInvariant(
        rel_path="persistence/aurora/_bindings.py",
        feature="legacy Aurora binding lineage validation",
        required=("def validate_lineage(", "self.validate_lineage("),
    ),
    FileInvariant(
        rel_path="agent/title_generator.py",
        feature="Cmd+Shift+E short-name suggestion helper",
        required=("def build_short_name_input(", "def suggest_short_name("),
    ),
    FileInvariant(
        rel_path="gateway/session_llm_oneshot.py",
        feature="session.title.suggest authority handler",
        required=("'session.title.suggest':", "async def suggest_title("),
    ),
    FileInvariant(
        rel_path="tui_gateway/methods_session_control.py",
        feature="session.title.suggest tui_gateway handler",
        required=('@method("session.title.suggest")',),
    ),
    FileInvariant(
        rel_path="tui_gateway/server.py",
        feature="session.title.suggest in _LONG_HANDLERS",
        required=('"session.title.suggest"',),
    ),
    FileInvariant(
        rel_path="tui_gateway/contracts/sessions.py",
        feature="session.title.suggest wire contract",
        required=('method("session.title.suggest",',),
    ),
)


def check_repo(root: Path = ROOT) -> list[str]:
    """Return a list of violated fork invariants under ``root`` (empty means pass)."""
    failures: list[str] = []
    for rel in REQUIRED_FILES:
        target = root / rel
        if not target.is_file():
            failures.append(f"missing required fork file: {rel}")
        elif target.stat().st_size == 0:
            failures.append(f"empty required fork file: {rel}")

    for rule in CONTENT_INVARIANTS:
        target = root / rule.rel_path
        if not target.is_file():
            if rule.rel_path not in REQUIRED_FILES:
                failures.append(f"missing invariant file: {rule.rel_path} ({rule.feature})")
            continue
        text = target.read_text(encoding="utf-8-sig", errors="replace")
        if any(SUPPRESS_MARKER in line and rule.feature in line for line in text.splitlines()):
            continue
        # Backward-compatible explicit file-level opt-out when comment names the marker cleanly.
        if any(f"# {SUPPRESS_MARKER}" in line or f"// {SUPPRESS_MARKER}" in line for line in text.splitlines()):
            continue
        missing = [needle for needle in rule.required if needle not in text]
        if missing:
            failures.append(f"{rule.rel_path} ({rule.feature}): missing {missing}")
        present_forbidden = [needle for needle in rule.forbidden if needle in text]
        if present_forbidden:
            failures.append(f"{rule.rel_path} ({rule.feature}): forbidden pattern restored {present_forbidden}")

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root to verify")
    args = parser.parse_args(argv)
    failures = check_repo(args.root.resolve())
    if failures:
        print("check_fork_invariants: fork regression(s) detected:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"check_fork_invariants: OK ({len(REQUIRED_FILES)} files, {len(CONTENT_INVARIANTS)} content rules)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
