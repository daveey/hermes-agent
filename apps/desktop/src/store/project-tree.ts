import { atom } from 'nanostores'

import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import { rememberRowTimers } from '@/app/chat/sidebar/session-row-timer-memory'
import type { SessionInfo } from '@/types/hermes'

/** Loaded previews and drill-in lanes, not complete id-only membership. */
export function projectTreeSessionRows(tree: readonly SidebarProjectTree[]): SessionInfo[] {
  return tree.flatMap(project => [
    ...(project.previewSessions ?? []),
    ...(project.repos ?? []).flatMap(repo => repo.groups.flatMap(group => group.sessions))
  ])
}

// The project tree atom lives in this leaf so store/session-states.ts can
// read it (a focused tile's session is often older than the paginated recents
// page, so the tree is the only loaded copy of its row, #76535) without
// pulling store/projects.ts — and through it store/gateway.ts — into every
// suite that partially mocks the gateway. store/projects.ts owns all writes
// and re-exports the atom so existing call sites keep their import path.
export const $projectTree = atom<SidebarProjectTree[]>([])

// Virtualized project rows can receive a known-zero update without mounting.
$projectTree.listen(projects => {
  for (const project of projects) {
    project.previewSessions?.forEach(rememberRowTimers)

    // Boot snapshots may contain an unhydrated project with no repo lanes.
    for (const repo of project.repos ?? []) {
      for (const group of repo.groups) {
        group.sessions.forEach(rememberRowTimers)
      }
    }
  }
})
