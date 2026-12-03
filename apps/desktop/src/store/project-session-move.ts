import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import type { SessionInfo } from '@/hermes'
import { ALL_PROFILES } from '@/store/profile'
import { sessionMatchesStoredId } from '@/store/session'
import { tombstoneRowIds } from '@/store/session-removal'

interface PendingSessionMove {
  connectionId: null | string
  matchIds: Set<string>
  originalSession: SessionInfo | null
  originalSourceProjectId: null | string
  profile: string
  session: SessionInfo | null
  settledAtGeneration: null | number
  targetProjectId: string
  token: number
}

export interface OptimisticSessionMoveHandle {
  confirm: (updatedSession: SessionInfo | null, settledAtGeneration: number) => boolean
  nextTree: SidebarProjectTree[]
  rollback: (currentTree: SidebarProjectTree[], previewLimit: number) => {
    applied: boolean
    nextTree: SidebarProjectTree[]
    originalSession: SessionInfo | null
  }
}

let nextSessionMoveToken = 0
const pendingSessionMoves = new Map<number, PendingSessionMove>()

/** Clear module-level pending moves between isolated unit tests. */
export function resetPendingSessionMoves(): void {
  pendingSessionMoves.clear()
}

function collectSessionMatchIds(sessionId: string, session: SessionInfo | null | undefined): Set<string> {
  const ids = new Set<string>([sessionId])

  if (session) {
    for (const id of tombstoneRowIds(session)) {
      ids.add(id)
    }
  }

  return ids
}

function setsIntersect(a: ReadonlySet<string>, b: ReadonlySet<string>): boolean {
  for (const id of a) {
    if (b.has(id)) {
      return true
    }
  }

  return false
}

function sessionMatchesAnyId(session: SessionInfo, matchIds: ReadonlySet<string>): boolean {
  return tombstoneRowIds(session).some(id => matchIds.has(id))
}

export function findSessionInProjectTree(tree: readonly SidebarProjectTree[], sessionId: string): SessionInfo | null {
  for (const project of tree) {
    const fromPreview = project.previewSessions?.find(s => sessionMatchesStoredId(s, sessionId))

    if (fromPreview) {
      return fromPreview
    }

    for (const repo of project.repos) {
      for (const group of repo.groups) {
        const fromLane = group.sessions.find(s => sessionMatchesStoredId(s, sessionId))

        if (fromLane) {
          return fromLane
        }
      }
    }
  }

  return null
}

function projectOwnsAnyId(project: SidebarProjectTree, matchIds: ReadonlySet<string>): boolean {
  return (
    Boolean(project.sessionIds?.some(id => matchIds.has(id))) ||
    Boolean(project.previewSessions?.some(s => sessionMatchesAnyId(s, matchIds))) ||
    project.repos.some(repo => repo.groups.some(group => group.sessions.some(s => sessionMatchesAnyId(s, matchIds))))
  )
}

function removeSessionFromProjectRepos(
  repos: SidebarProjectTree['repos'],
  matchIds: ReadonlySet<string>
): { changed: boolean; repos: SidebarProjectTree['repos'] } {
  let changed = false

  const nextRepos = repos.map(repo => {
    let repoChanged = false

    const groups = repo.groups.map(group => {
      const kept = group.sessions.filter(s => !sessionMatchesAnyId(s, matchIds))

      if (kept.length === group.sessions.length) {
        return group
      }

      repoChanged = true

      return { ...group, sessions: kept }
    })

    if (!repoChanged) {
      return repo
    }

    changed = true

    return { ...repo, groups, sessionCount: groups.reduce((n, g) => n + g.sessions.length, 0) }
  })

  return { changed, repos: changed ? nextRepos : repos }
}

function removeSessionFromProjectNode(project: SidebarProjectTree, matchIds: ReadonlySet<string>): SidebarProjectTree {
  const nextSessionIds = project.sessionIds?.filter(id => !matchIds.has(id))
  const hadId = nextSessionIds !== undefined && nextSessionIds.length !== project.sessionIds!.length

  const nextPreviews = project.previewSessions?.filter(s => !sessionMatchesAnyId(s, matchIds))
  const hadPreview = nextPreviews !== undefined && nextPreviews.length !== project.previewSessions!.length

  const { changed: reposChanged, repos } = removeSessionFromProjectRepos(project.repos, matchIds)

  if (!hadId && !hadPreview && !reposChanged) {
    return project
  }

  return {
    ...project,
    ...(hadId ? { sessionIds: nextSessionIds } : {}),
    ...(hadPreview ? { previewSessions: nextPreviews } : {}),
    repos,
    sessionCount: Math.max(0, project.sessionCount - 1)
  }
}

function addSessionToProjectNode(
  project: SidebarProjectTree,
  move: Pick<PendingSessionMove, 'matchIds' | 'session'>,
  previewLimit: number
): SidebarProjectTree {
  const alreadyOwned = projectOwnsAnyId(project, move.matchIds)
  const primaryId = move.session?.id ?? [...move.matchIds][0]
  const hasId = Boolean(project.sessionIds?.some(id => move.matchIds.has(id)))
  const nextSessionIds = hasId ? project.sessionIds : [...(project.sessionIds ?? []), primaryId]
  const nextCount = alreadyOwned ? project.sessionCount : project.sessionCount + 1

  if (hasId && !move.session) {
    return project
  }

  let nextPreviews = project.previewSessions
  let nextLastActive = project.lastActive

  if (move.session) {
    const movedRow = move.session
    const recency = Number(movedRow.last_active || movedRow.started_at || 0)
    nextLastActive = Math.max(nextLastActive ?? 0, recency)

    const existing = nextPreviews ?? []
    nextPreviews = [movedRow, ...existing.filter(s => !sessionMatchesAnyId(s, move.matchIds))]
      .sort((a, b) => Number(b.last_active || b.started_at || 0) - Number(a.last_active || a.started_at || 0))
      .slice(0, Math.max(previewLimit, existing.length))
  }

  return {
    ...project,
    ...(nextSessionIds !== undefined ? { sessionIds: nextSessionIds } : {}),
    ...(nextPreviews !== undefined ? { previewSessions: nextPreviews } : {}),
    ...(nextLastActive !== undefined ? { lastActive: nextLastActive } : {}),
    sessionCount: nextCount
  }
}

function applyOptimisticSessionMoveToTree(
  tree: SidebarProjectTree[],
  move: Pick<PendingSessionMove, 'matchIds' | 'session' | 'targetProjectId'>,
  previewLimit: number
): SidebarProjectTree[] {
  if (!tree.some(node => node.id === move.targetProjectId)) {
    return tree
  }

  let changed = false

  const nextTree = tree.map(project => {
    const updated =
      project.id === move.targetProjectId
        ? addSessionToProjectNode(project, move, previewLimit)
        : removeSessionFromProjectNode(project, move.matchIds)

    changed ||= updated !== project

    return updated
  })

  return changed ? nextTree : tree
}

/** Register an optimistic session-to-project move, return the patched tree, and expose
 *  token-guarded `confirm`/`rollback` callbacks so rapid or lineage-rotated moves never clobber each other. */
export function startOptimisticSessionMove(
  tree: SidebarProjectTree[],
  params: {
    connectionId: null | string
    originalSession: SessionInfo | null
    previewLimit: number
    profile: string
    session: SessionInfo | null
    sessionId: string
    targetProjectId: string
  }
): OptimisticSessionMoveHandle {
  const token = ++nextSessionMoveToken
  const matchIds = collectSessionMatchIds(params.sessionId, params.session ?? params.originalSession)
  let originalSession = params.originalSession
  let originalSourceProjectId = tree.find(node => projectOwnsAnyId(node, matchIds))?.id ?? null

  // Supersede any in-flight move for the same conversation (including across lineage-rotated ids)
  // while preserving the pre-chain origin so a double failure rolls all the way back to the start.
  for (const [existingToken, existing] of pendingSessionMoves) {
    if (
      existing.connectionId === params.connectionId &&
      existing.profile === params.profile &&
      setsIntersect(existing.matchIds, matchIds)
    ) {
      originalSession = existing.originalSession
      originalSourceProjectId = existing.originalSourceProjectId
      existing.matchIds.forEach(id => matchIds.add(id))
      pendingSessionMoves.delete(existingToken)
    }
  }

  const pendingMove: PendingSessionMove = {
    connectionId: params.connectionId,
    matchIds,
    originalSession,
    originalSourceProjectId,
    profile: params.profile,
    session: params.session,
    settledAtGeneration: null,
    targetProjectId: params.targetProjectId,
    token
  }

  pendingSessionMoves.set(token, pendingMove)

  return {
    confirm: (updatedSession, settledAtGeneration) => {
      if (!pendingSessionMoves.has(token)) {
        return false
      }

      pendingMove.settledAtGeneration = settledAtGeneration
      pendingMove.session = updatedSession

      return true
    },
    nextTree: applyOptimisticSessionMoveToTree(tree, pendingMove, params.previewLimit),
    rollback: (currentTree, previewLimit) => {
      if (!pendingSessionMoves.has(token)) {
        return { applied: false, nextTree: currentTree, originalSession: null }
      }

      pendingSessionMoves.delete(token)

      const nextTree = pendingMove.originalSourceProjectId
        ? applyOptimisticSessionMoveToTree(
            currentTree,
            {
              matchIds: pendingMove.matchIds,
              session: pendingMove.originalSession,
              targetProjectId: pendingMove.originalSourceProjectId
            },
            previewLimit
          )
        : currentTree

      return { applied: true, nextTree, originalSession: pendingMove.originalSession }
    }
  }
}

/** Re-apply in-flight or unconfirmed session moves over an incoming `projects.tree` payload.
 *  Prunes any settled move once a `projects.tree` refresh initiated AFTER confirmation arrives
 *  (so deleted/archived or externally-moved sessions are never resurrected). */
export function applyPendingMovesToProjects(
  projects: SidebarProjectTree[],
  connectionId: null | string,
  activeProfile: null | string,
  previewLimit: number,
  refreshGeneration: number,
  removedIds: ReadonlySet<string>
): SidebarProjectTree[] {
  if (!pendingSessionMoves.size) {
    return projects
  }

  let next = projects

  for (const [token, move] of pendingSessionMoves) {
    if (move.connectionId !== connectionId) {
      continue
    }

    if (activeProfile && activeProfile !== ALL_PROFILES && move.profile !== activeProfile) {
      continue
    }

    if (setsIntersect(move.matchIds, removedIds)) {
      if (move.settledAtGeneration !== null) {
        pendingSessionMoves.delete(token)
      }

      continue
    }

    // A refresh started strictly after `confirm()` reflects the committed backend state;
    // prune unconditionally so deleted, archived, or externally-relocated sessions are trusted.
    if (move.settledAtGeneration !== null && refreshGeneration > move.settledAtGeneration) {
      pendingSessionMoves.delete(token)

      continue
    }

    next = applyOptimisticSessionMoveToTree(next, move, previewLimit)
  }

  return next
}
