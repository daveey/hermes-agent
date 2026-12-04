import { useStore } from '@nanostores/react'
import { useEffect, useMemo } from 'react'

import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import type { Translations } from '@/i18n'
import { sessionTitle } from '@/lib/chat-runtime'
import { type IconComponent, Plus } from '@/lib/icons'
import { $moveToProjectTarget, type MoveToProjectTarget } from '@/store/command-palette'
import { notify, notifyError } from '@/store/notifications'
import { moveSessionToProject, moveToProjectTargets, openProjectCreate, refreshProjectTree } from '@/store/projects'
import { createProjectAndMoveSession } from '@/store/projects-create-and-move'
import { $selectedStoredSessionId, sessionMatchesStoredId } from '@/store/session'
import { $focusedStoredSessionId } from '@/store/session-focus'
import type { SessionInfo } from '@/types/hermes'

export interface MovePaletteItem {
  action?: string
  icon: IconComponent
  id: string
  keepOpen?: boolean
  keywords?: string[]
  label: string
  run: () => void
}

export interface MovePaletteGroup {
  heading?: string
  items: MovePaletteItem[]
}

export interface MovePalettePage {
  groups: MovePaletteGroup[]
  placeholder: string
  title: string
}

function buildMoveToProjectPage(params: {
  codiconIcon: (name: string) => IconComponent
  liveSessions: readonly SessionInfo[]
  projectTree: readonly SidebarProjectTree[]
  search: string
  t: Translations
  target: MoveToProjectTarget | null
}): MovePalettePage {
  const { codiconIcon, liveSessions, projectTree, search, t, target } = params
  const p = t.sidebar.projects
  const session = target ? liveSessions.find(s => sessionMatchesStoredId(s, target.sessionId)) : undefined
  const title = session ? sessionTitle(session) : p.moveToProject
  const typed = search.trim()
  const typedKey = typed.toLowerCase()
  const typedIsNew = Boolean(typed) && !projectTree.some(node => node.label.trim().toLowerCase() === typedKey)

  const createItems: MovePaletteItem[] = !target
    ? []
    : typedIsNew
      ? [
          {
            icon: Plus,
            id: 'move-to-project-create',
            keywords: ['create', 'new', 'project', typed],
            label: p.createAndMove(typed),
            run: () => {
              createProjectAndMoveSession(target.sessionId, typed, target.profile)
                .then(() => notify({ durationMs: 2_000, kind: 'success', message: p.movedTo(typed) }))
                .catch(err => notifyError(err, p.moveFailed))
            }
          }
        ]
      : !typed
        ? [
            {
              icon: Plus,
              id: 'move-to-project-new',
              keywords: ['create', 'new', 'project'],
              label: p.newButton,
              run: () => openProjectCreate({ moveSession: { profile: target.profile, sessionId: target.sessionId } })
            }
          ]
        : []

  return {
    title: p.moveToProject,
    placeholder: p.movePlaceholder(title),
    groups: target
      ? [
          {
            heading: t.commandCenter.projects,
            items: moveToProjectTargets(projectTree, liveSessions, target.sessionId).map(node => ({
              icon: codiconIcon(node.icon || 'folder-library'),
              id: `move-to-project-${node.id}`,
              keywords: ['project', 'move', node.label, ...(node.path ? [node.path] : [])],
              label: node.label,
              run: () => {
                moveSessionToProject(target.sessionId, node.id, target.profile)
                  .then(() => notify({ durationMs: 2_000, kind: 'success', message: p.movedTo(node.label) }))
                  .catch(err => notifyError(err, p.moveFailed))
              }
            }))
          },
          ...(createItems.length ? [{ items: createItems }] : [])
        ]
      : []
  }
}

export function buildRootMoveToProjectGroup(params: {
  codiconIcon: (name: string) => IconComponent
  currentSessionId: string
  liveSessions: readonly SessionInfo[]
  openMovePage: () => void
  projectTree: readonly SidebarProjectTree[]
  t: Translations
}): MovePaletteGroup {
  const { codiconIcon, currentSessionId, liveSessions, openMovePage, projectTree, t } = params
  const session = liveSessions.find(s => sessionMatchesStoredId(s, currentSessionId))
  const p = t.sidebar.projects
  const targets = moveToProjectTargets(projectTree, liveSessions, currentSessionId)
  const profile = session?.profile || undefined

  return {
    heading: p.moveToProject,
    items: [
      {
        action: 'session.moveToProject',
        icon: codiconIcon('folder-library'),
        id: 'move-current-to-project-picker',
        keywords: ['move', 'assign', 'project', 'session'],
        label: t.keybinds.actions['session.moveToProject'],
        keepOpen: true,
        run: () => {
          $moveToProjectTarget.set({ profile, sessionId: currentSessionId })
          openMovePage()
        }
      },
      ...targets.map(node => ({
        icon: codiconIcon(node.icon || 'folder-library'),
        id: `move-current-to-project-${node.id}`,
        keywords: ['move', 'assign', 'project', node.label, ...(node.path ? [node.path] : [])],
        label: `${p.moveToProject}: ${node.label}`,
        run: () => {
          moveSessionToProject(currentSessionId, node.id, profile)
            .then(() => notify({ durationMs: 2_000, kind: 'success', message: p.movedTo(node.label) }))
            .catch(err => notifyError(err, p.moveFailed))
        }
      }))
    ]
  }
}

export function useMoveToProjectPalette(params: {
  codiconIcon: (name: string) => IconComponent
  liveSessions: readonly SessionInfo[]
  openMovePage: () => void
  page: string | null
  projectTree: readonly SidebarProjectTree[]
  search: string
  t: Translations
}): { movePage: MovePalettePage; rootMoveGroup: MovePaletteGroup | null } {
  const { codiconIcon, liveSessions, openMovePage, page, projectTree, search, t } = params
  const moveTarget = useStore($moveToProjectTarget)
  const selectedStoredSessionId = useStore($selectedStoredSessionId)
  const focusedStoredSessionId = useStore($focusedStoredSessionId)
  const currentSessionId = selectedStoredSessionId || focusedStoredSessionId || null

  useEffect(() => {
    if (page === 'move-to-project') {
      void refreshProjectTree()
    }
  }, [page])

  const movePage = useMemo<MovePalettePage>(
    () => buildMoveToProjectPage({ codiconIcon, liveSessions, projectTree, search, t, target: moveTarget }),
    [codiconIcon, liveSessions, moveTarget, projectTree, search, t]
  )

  const rootMoveGroup = useMemo<MovePaletteGroup | null>(
    () =>
      currentSessionId
        ? buildRootMoveToProjectGroup({ codiconIcon, currentSessionId, liveSessions, openMovePage, projectTree, t })
        : null,
    [codiconIcon, currentSessionId, liveSessions, openMovePage, projectTree, t]
  )

  return { movePage, rootMoveGroup }
}
