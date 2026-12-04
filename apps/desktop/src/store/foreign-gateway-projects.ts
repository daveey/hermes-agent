import { replaceEqualDeep } from '@tanstack/react-query'
import { atom } from 'nanostores'

import {
  mapForeignGatewayProjectNode,
  parseGatewayProjectId
} from '@/app/chat/sidebar/projects/gateway-project-rows'
import { overlayLiveLanes, type SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import type { DesktopConnectionsRegistry } from '@/global'
import { hermesApi, type SessionInfo } from '@/hermes'
import { isMissingRestEndpoint } from '@/lib/gateway-rpc'
import { stampRowsWithOwningConnection } from '@/lib/session-owner-stamp'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { normalizeProfileKey } from '@/store/profile'
import { $removedSessionIds } from '@/store/session-removal'

import { applyPendingMovesToProjects } from './project-session-move'

export interface ProjectRowOwner {
  connectionId: null | string
  // `local` served as an active registry SECONDARY: its bare rows would
  // resolve to the window primary, so they need the owner tag.
  stampLocal: boolean
}

export interface ProjectTreeErrorItem {
  error?: string
  profile?: string
}

export interface ProjectTreePayload {
  projects: SidebarProjectTree[]
  active_id: null | string
  scoped_session_ids: string[]
  errors?: ProjectTreeErrorItem[]
}

// Per-gateway `/api/profiles/projects/tree` snapshots for non-active registry
// gateways in All-Profiles mode, cached independently with stale-while-revalidate.
export const $foreignGatewayProjectTrees = atom<ReadonlyMap<string, SidebarProjectTree[]>>(new Map())

interface ConnectionsChangedBridge {
  onChanged?: (cb: (payload: { connectionId?: unknown; reason?: unknown }) => void) => (() => void) | void
  onConnectionsChanged?: (cb: (payload: { connectionId?: unknown; reason?: unknown }) => void) => (() => void) | void
}

let boundConnectionsBridge: ConnectionsChangedBridge | null = null
let unbindConnectionsBridge: (() => void) | undefined

export function evictForeignGatewayProjectTree(connectionId: string): void {
  const id = connectionId.trim()

  if (!id || !$foreignGatewayProjectTrees.get().has(id)) {
    return
  }

  const next = new Map($foreignGatewayProjectTrees.get())
  next.delete(id)
  $foreignGatewayProjectTrees.set(next)
}

export function ensureForeignTreeConnectionsListener(): void {
  if (typeof window === 'undefined') {
    return
  }

  const bridge = (window.hermesDesktop?.connections ?? null) as ConnectionsChangedBridge | null

  if (bridge === boundConnectionsBridge) {
    return
  }

  unbindConnectionsBridge?.()
  unbindConnectionsBridge = undefined
  boundConnectionsBridge = bridge

  const subscribe = bridge?.onChanged ?? bridge?.onConnectionsChanged

  if (!subscribe) {
    return
  }

  const off = subscribe.call(bridge, payload => {
    if (!payload || typeof payload.connectionId !== 'string' || payload.reason === 'saved') {
      return
    }

    evictForeignGatewayProjectTree(payload.connectionId)
  })

  if (typeof off === 'function') {
    unbindConnectionsBridge = off
  }
}

export function _resetForeignGatewayProjectTreesForTests(): void {
  unbindConnectionsBridge?.()
  unbindConnectionsBridge = undefined
  boundConnectionsBridge = null
  $foreignGatewayProjectTrees.set(new Map())
}

function pruneHiddenOrRemovedConnections(registry: ReturnType<typeof $connectionsRegistry.get>): void {
  const current = $foreignGatewayProjectTrees.get()

  if (!current.size) {
    return
  }

  if (!registry) {
    $foreignGatewayProjectTrees.set(new Map())

    return
  }

  const visibleIds = new Set(
    registry.connections.filter(entry => !(entry as { hidden?: boolean }).hidden).map(entry => entry.id)
  )

  let changed = false
  const next = new Map<string, SidebarProjectTree[]>()

  for (const [id, tree] of current) {
    if (visibleIds.has(id)) {
      next.set(id, tree)
    } else {
      changed = true
    }
  }

  if (changed) {
    $foreignGatewayProjectTrees.set(next)
  }
}

$connectionsRegistry.listen(pruneHiddenOrRemovedConnections)

export function hasMultipleVisibleConnections(
  registry: DesktopConnectionsRegistry | null = $connectionsRegistry.get()
): boolean {
  const connections = registry?.connections

  if (!connections || connections.length <= 1) {
    return false
  }

  let visible = 0

  for (const entry of connections) {
    if (!(entry as { hidden?: boolean }).hidden) {
      visible += 1

      if (visible > 1) {
        return true
      }
    }
  }

  return false
}

export function findForeignGatewayProjectNode(id: string): SidebarProjectTree | undefined {
  const foreign = parseGatewayProjectId(id)

  if (!foreign) {
    return undefined
  }

  const rawNodes = $foreignGatewayProjectTrees.get().get(foreign.connectionId)
  const match = rawNodes?.find(node => ((node.path || '').trim() || node.id) === foreign.key)

  return match ? mapForeignGatewayProjectNode(foreign.connectionId, match) : undefined
}

function stampProjectSessions(sessions: SessionInfo[], owner: ProjectRowOwner): SessionInfo[] {
  if (owner.connectionId !== 'local') {
    return stampRowsWithOwningConnection(sessions, owner.connectionId)
  }

  return owner.stampLocal
    ? sessions.map(session => (session.connection_id?.trim() ? session : { ...session, connection_id: 'local' }))
    : sessions
}

export function tagProjectSessionConnection(project: SidebarProjectTree, owner: ProjectRowOwner): SidebarProjectTree {
  if (!owner.connectionId || (owner.connectionId === 'local' && !owner.stampLocal)) {
    return project
  }

  return {
    ...project,
    ...(project.previewSessions ? { previewSessions: stampProjectSessions(project.previewSessions, owner) } : {}),
    repos: project.repos.map(repo => ({
      ...repo,
      groups: repo.groups.map(group => ({ ...group, sessions: stampProjectSessions(group.sessions, owner) }))
    }))
  }
}

function projectHasProfileInSet(project: SidebarProjectTree, failedProfiles: ReadonlySet<string>): boolean {
  if (project.profile && failedProfiles.has(normalizeProfileKey(project.profile))) {
    return true
  }

  const allSessions = [
    ...(project.previewSessions ?? []),
    ...project.repos.flatMap(repo => repo.groups.flatMap(group => group.sessions))
  ]

  return allSessions.some(session => failedProfiles.has(normalizeProfileKey(session.profile)))
}

export function preservePartialErrorProjects(
  incoming: SidebarProjectTree[],
  previous: SidebarProjectTree[],
  errors?: ProjectTreeErrorItem[]
): SidebarProjectTree[] {
  if (!errors?.length || !previous.length) {
    return incoming
  }

  if (!incoming.length) {
    return previous
  }

  const failedProfiles = new Set(
    errors.map(item => (item.profile ? normalizeProfileKey(item.profile) : '')).filter(Boolean)
  )

  if (!failedProfiles.size) {
    return incoming
  }

  const incomingIds = new Set(incoming.map(project => project.id))

  const retained = previous.filter(
    project => !incomingIds.has(project.id) && projectHasProfileInSet(project, failedProfiles)
  )

  return retained.length ? [...incoming, ...retained].sort((a, b) => (b.lastActive ?? 0) - (a.lastActive ?? 0)) : incoming
}

function restErrorStatus(error: unknown): number | null {
  if (error && typeof error === 'object') {
    const candidate = (error as { statusCode?: unknown }).statusCode ?? (error as { status?: unknown }).status

    if (typeof candidate === 'number' && Number.isFinite(candidate)) {
      return candidate
    }
  }

  const message = error instanceof Error ? error.message : String(error ?? '')
  const match = message.match(/(?:^\s*|error:\s*|http\s+)(4\d\d|5\d\d)\b/i)

  return match ? Number(match[1]) : null
}

function shouldEvictForeignTreeOnError(error: unknown): boolean {
  if (isMissingRestEndpoint(error)) {
    return true
  }

  const status = restErrorStatus(error)

  return status !== null && status >= 400 && status < 500 && status !== 408 && status !== 429
}

function applyOneForeignTreeOutcome(
  next: Map<string, SidebarProjectTree[]>,
  connectionId: string,
  outcome: PromiseSettledResult<{ connectionId: string; res: ProjectTreePayload }>,
  previewLimit: number,
  generation: number,
  tombstones: ReadonlySet<string>
): boolean {
  if (outcome.status !== 'fulfilled') {
    return shouldEvictForeignTreeOnError(outcome.reason) ? next.delete(connectionId) : false
  }

  const { res } = outcome.value
  const previous = next.get(connectionId) ?? []

  if ((res.errors?.length ?? 0) > 0 && (res.projects?.length ?? 0) === 0 && previous.length > 0) {
    return false
  }

  const foreignOwner: ProjectRowOwner = { connectionId, stampLocal: connectionId === 'local' }

  const tagged = applyPendingMovesToProjects(
    (res.projects ?? []).map(project => tagProjectSessionConnection(project, foreignOwner)),
    connectionId,
    null,
    previewLimit,
    generation,
    tombstones
  )

  const merged = preservePartialErrorProjects(tagged, previous, res.errors)
  const stabilized = replaceEqualDeep(previous, merged)

  if (stabilized === previous && next.has(connectionId)) {
    return false
  }

  next.set(connectionId, stabilized)

  return true
}

export async function refreshForeignGatewayProjectTrees(options: {
  generation: number
  isStillCurrent: () => boolean
  ownerConnectionId: null | string
  previewLimit: number
  timeoutMs: number
}): Promise<void> {
  const registry = $connectionsRegistry.get()
  ensureForeignTreeConnectionsListener()

  if (!registry) {
    return
  }

  const activeId = options.ownerConnectionId || registry.primary || null
  const targets = registry.connections.filter(entry => !(entry as { hidden?: boolean }).hidden && entry.id !== activeId)

  if (!targets.length) {
    if (activeId && $foreignGatewayProjectTrees.get().has(activeId)) {
      const cleaned = new Map($foreignGatewayProjectTrees.get())
      cleaned.delete(activeId)
      $foreignGatewayProjectTrees.set(cleaned)
    }

    return
  }

  const settled = await Promise.allSettled(
    targets.map(async entry => {
      const res = await hermesApi<ProjectTreePayload>({
        connectionId: entry.id,
        passive: true,
        path: `/api/profiles/projects/tree?preview_limit=${options.previewLimit}`,
        timeoutMs: options.timeoutMs
      })

      return { connectionId: entry.id, res }
    })
  )

  if (!options.isStillCurrent()) {
    return
  }

  const next = new Map($foreignGatewayProjectTrees.get())
  let changed = Boolean(activeId && next.delete(activeId))
  const tombstones = $removedSessionIds.get()

  for (let i = 0; i < targets.length; i += 1) {
    changed =
      applyOneForeignTreeOutcome(next, targets[i].id, settled[i], options.previewLimit, options.generation, tombstones) ||
      changed
  }

  if (changed) {
    $foreignGatewayProjectTrees.set(next)
  }
}

export async function fetchForeignGatewayProjectSessions(
  projectId: string,
  timeoutMs: number,
  isCurrent: () => boolean
): Promise<SidebarProjectTree | null> {
  const foreignTarget = parseGatewayProjectId(projectId)

  if (!foreignTarget) {
    return null
  }

  const cachedRaw = $foreignGatewayProjectTrees
    .get()
    .get(foreignTarget.connectionId)
    ?.find(node => ((node.path || '').trim() || node.id) === foreignTarget.key)

  if (cachedRaw && cachedRaw.sessionCount <= (cachedRaw.previewSessions?.length ?? 0)) {
    const mapped = mapForeignGatewayProjectNode(foreignTarget.connectionId, cachedRaw)

    return overlayLiveLanes(mapped, mapped.previewSessions ?? [])
  }

  try {
    const res = await hermesApi<ProjectTreePayload>({
      connectionId: foreignTarget.connectionId,
      passive: true,
      path: '/api/profiles/projects/tree?preview_limit=2000',
      timeoutMs
    })

    if (!isCurrent()) {
      return null
    }

    const rawMatch = (res.projects ?? []).find(node => ((node.path || '').trim() || node.id) === foreignTarget.key)

    if (!rawMatch) {
      return null
    }

    const tagged = tagProjectSessionConnection(rawMatch, {
      connectionId: foreignTarget.connectionId,
      stampLocal: foreignTarget.connectionId === 'local'
    })

    const mapped = mapForeignGatewayProjectNode(foreignTarget.connectionId, tagged)

    return overlayLiveLanes(mapped, mapped.previewSessions ?? [])
  } catch {
    return null
  }
}

const sessionOwnerIdentity = (session: SessionInfo, fallbackOwner: null | string = null): string =>
  JSON.stringify([session.connection_id?.trim() || fallbackOwner || '', normalizeProfileKey(session.profile), session.id])

/** Flatten unique SessionInfo rows hydrated inside `$foreignGatewayProjectTrees`
 *  so sidebar pin resolution and client search still see excluded gateways. */
export function flattenForeignGatewayProjectSessions(
  foreignTrees: ReadonlyMap<string, SidebarProjectTree[]> = $foreignGatewayProjectTrees.get(),
  excludeConnectionId?: null | string
): SessionInfo[] {
  if (!foreignTrees.size) {
    return []
  }

  const out: SessionInfo[] = []
  const seen = new Set<string>()
  const skipId = excludeConnectionId?.trim() || null

  for (const [connectionId, nodes] of foreignTrees) {
    if (skipId && connectionId === skipId) {
      continue
    }

    const collect = (raw: SessionInfo) => {
      const session = raw.connection_id?.trim() ? raw : { ...raw, connection_id: connectionId }
      const key = sessionOwnerIdentity(session)

      if (!seen.has(key)) {
        seen.add(key)
        out.push(session)
      }
    }

    for (const node of nodes) {
      for (const session of node.previewSessions ?? []) {
        collect(session)
      }

      for (const repo of node.repos) {
        for (const group of repo.groups) {
          for (const session of group.sessions) {
            collect(session)
          }
        }
      }
    }
  }

  return out
}

/** Merge `secondary` sessions onto `primary` without duplicate `(owner, profile, id)`
 *  entries; keeps `primary` by reference when nothing new is appended. */
export function mergeUniqueOwnerSessions(
  primary: readonly SessionInfo[],
  secondary: readonly SessionInfo[],
  fallbackPrimaryOwner: null | string = null
): SessionInfo[] {
  if (!secondary.length) {
    return primary as SessionInfo[]
  }

  const seen = new Set(primary.map(session => sessionOwnerIdentity(session, fallbackPrimaryOwner)))
  const extra: SessionInfo[] = []

  for (const session of secondary) {
    const key = sessionOwnerIdentity(session, fallbackPrimaryOwner)

    if (!seen.has(key)) {
      seen.add(key)
      extra.push(session)
    }
  }

  return extra.length ? [...primary, ...extra] : (primary as SessionInfo[])
}
