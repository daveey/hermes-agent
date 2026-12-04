import type { NewSessionSplitHandler } from '@/app/chat/new-session-drag'
import { isUnderPath } from '@/lib/path-compare'
import type { AgentProfileRoute } from '@/store/profile'
import type { SessionInfo } from '@/types/hermes'

import {
  branchLaneId,
  NO_PROJECT_ID,
  ownerOf,
  reconcileEnteredProjectSessions,
  type SessionOwnerKey,
  sessionRecency,
  type SidebarProjectTree,
  type SidebarWorkspaceTree
} from './workspace-groups'

/** The folder a row from another gateway files under: its repo root, else its cwd, else none (Home). */
const rowAnchor = (session: SessionInfo): string => (session.git_repo_root || '').trim() || (session.cwd || '').trim()

const basename = (path: string): string =>
  path
    .replace(/[\\/]+$/, '')
    .split(/[\\/]/)
    .pop() || path

/** Id of a project that exists only on another gateway: [gateway, folder], never a local path,
 *  so a same-named folder on this machine stays a separate project. */
export const gatewayProjectId = (connectionId: string, path: string): string =>
  JSON.stringify(['gateway-project', connectionId, path])

/** Parse a `gatewayProjectId` back into `{ connectionId, key }`, or null for window-gateway ids. */
export function parseGatewayProjectId(id: string): { connectionId: string; key: string } | null {
  if (!id.startsWith('["gateway-project",')) {
    return null
  }

  try {
    const parsed = JSON.parse(id) as unknown

    if (
      Array.isArray(parsed) &&
      parsed.length === 3 &&
      parsed[0] === 'gateway-project' &&
      typeof parsed[1] === 'string' &&
      parsed[1].trim() &&
      typeof parsed[2] === 'string'
    ) {
      return { connectionId: parsed[1].trim(), key: parsed[2] }
    }
  } catch {
    // Ignore non-JSON or malformed project ids.
  }

  return null
}

const profileOf = (session: SessionInfo): string => (session.profile || '').trim() || 'default'

/** Convert a foreign gateway's `/api/profiles/projects/tree` node into a gateway-qualified sidebar node. */
export function mapForeignGatewayProjectNode(connectionId: string, node: SidebarProjectTree): SidebarProjectTree {
  const key = (node.path || '').trim() || node.id
  const id = gatewayProjectId(connectionId, key)
  const firstSession = node.previewSessions?.[0] ?? node.repos[0]?.groups[0]?.sessions[0]
  const profile = (node.profile || '').trim() || (firstSession ? profileOf(firstSession) : 'default')

  const sessionIds =
    node.sessionIds && node.sessionIds.length > 0
      ? node.sessionIds
      : (node.previewSessions ?? []).map(session => session.id)

  return {
    ...node,
    connectionId,
    id,
    profile,
    sessionIds
  }
}

/** A row's identity across gateways: two profiles or gateways can each hold the same durable id. */
export const sessionIdentityKey = (owner: string, session: SessionInfo): string =>
  JSON.stringify([owner, profileOf(session), session.id])

/** Add another gateway's rows to a window-gateway node. They never repeat the node's own rows
 *  (those belong to the window's gateway, even under the same id), only each other. */
function addToNode(
  node: SidebarProjectTree,
  rows: SessionInfo[],
  ownerOf: (s: SessionInfo) => string
): SidebarProjectTree {
  const seen = new Set<string>()

  const fresh = rows.filter(session => {
    const key = sessionIdentityKey(ownerOf(session), session)

    return !seen.has(key) && Boolean(seen.add(key))
  })

  if (!fresh.length) {
    return node
  }

  const known = node.sessionIds ?? []

  return {
    ...node,
    lastActive: Math.max(node.lastActive ?? 0, ...fresh.map(sessionRecency)),
    previewSessions: [...(node.previewSessions ?? []), ...fresh],
    sessionCount: node.sessionCount + fresh.length,
    sessionIds: [...known, ...fresh.map(session => session.id)]
  }
}

function gatewayProjectNode(connectionId: string, path: string, rows: SessionInfo[]): SidebarProjectTree {
  const id = gatewayProjectId(connectionId, path)
  const label = basename(path)
  const sessions = [...rows].sort((a, b) => sessionRecency(b) - sessionRecency(a))
  // New chats start on the profile last used in this folder on that gateway.
  const profile = profileOf(sessions[0])

  const repo: SidebarWorkspaceTree = {
    id,
    label,
    path,
    groups: [{ id: branchLaneId(path), label, path, isHome: true, isMain: true, sessions }],
    sessionCount: sessions.length
  }

  return {
    id,
    label,
    path,
    isAuto: true,
    connectionId,
    profile,
    repos: [repo],
    sessionCount: sessions.length,
    lastActive: Math.max(0, ...sessions.map(sessionRecency)),
    previewSessions: sessions,
    sessionIds: sessions.map(session => session.id)
  }
}

function mergeLiveIntoForeignNode(
  node: SidebarProjectTree,
  connectionId: string,
  liveRows: SessionInfo[]
): SidebarProjectTree {
  if (!liveRows.length) {
    return node
  }

  const known = new Set(node.sessionIds ?? [])
  const seen = new Set<string>()
  const mergedPreviews: SessionInfo[] = []
  let newCount = 0
  const addedIds: string[] = []

  for (const session of [...liveRows, ...(node.previewSessions ?? [])]) {
    const key = sessionIdentityKey(connectionId, session)

    if (seen.has(key)) {
      continue
    }

    seen.add(key)
    mergedPreviews.push(session)
  }

  for (const session of liveRows) {
    const inSnapshot =
      known.has(session.id) || (session._lineage_root_id != null && known.has(session._lineage_root_id))

    if (!inSnapshot && !addedIds.includes(session.id)) {
      newCount += 1
      addedIds.push(session.id)
    }
  }

  mergedPreviews.sort((a, b) => sessionRecency(b) - sessionRecency(a))
  const firstSession = mergedPreviews[0]
  const profile = firstSession ? profileOf(firstSession) : node.profile || 'default'

  return {
    ...node,
    lastActive: Math.max(node.lastActive ?? 0, ...liveRows.map(sessionRecency)),
    previewSessions: mergedPreviews,
    profile,
    sessionCount: node.sessionCount + newCount,
    sessionIds: addedIds.length ? [...(node.sessionIds ?? []), ...addedIds] : node.sessionIds
  }
}

function findMatchingForeignNodeIndex(nodes: SidebarProjectTree[], session: SessionInfo, folder: string): number {
  for (let i = 0; i < nodes.length; i += 1) {
    const ids = nodes[i].sessionIds ?? []

    if (ids.includes(session.id) || (session._lineage_root_id != null && ids.includes(session._lineage_root_id))) {
      return i
    }
  }

  let bestIdx = -1
  let bestLen = -1

  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    const paths = [node.path, ...node.repos.flatMap(repo => [repo.path, ...repo.groups.map(group => group.path)])]

    for (const candidate of paths) {
      const trimmed = (candidate || '').trim()

      if (trimmed && isUnderPath(trimmed, folder) && trimmed.length > bestLen) {
        bestLen = trimmed.length
        bestIdx = i
      }
    }
  }

  return bestIdx
}

interface FolderRowsBucket {
  connectionId: string
  path: string
  rows: SessionInfo[]
}

interface ForeignHomeExtras {
  count: number
  lastActive: number
  rows: SessionInfo[]
  sessionIds: string[]
}

function collectActiveForeignTrees(
  foreignTrees: ReadonlyMap<string, SidebarProjectTree[]> | undefined,
  foreignOwner: (session: SessionInfo) => null | string
): Map<string, SidebarProjectTree[]> {
  const active = new Map<string, SidebarProjectTree[]>()

  if (!foreignTrees?.size) {
    return active
  }

  for (const [connectionId, rawNodes] of foreignTrees) {
    if (foreignOwner({ connection_id: connectionId } as SessionInfo) === connectionId) {
      active.set(connectionId, rawNodes)
    }
  }

  return active
}

function addFolderBucketRow(byFolder: Map<string, FolderRowsBucket>, connectionId: string, path: string, row: SessionInfo) {
  const id = gatewayProjectId(connectionId, path)
  const bucket = byFolder.get(id) ?? { connectionId, path, rows: [] }

  bucket.rows.push(row)
  byFolder.set(id, bucket)
}

function partitionForeignSessions(
  live: SessionInfo[],
  foreignOwner: (session: SessionInfo) => null | string,
  activeForeignTrees: ReadonlyMap<string, SidebarProjectTree[]>
): {
  byFolder: Map<string, FolderRowsBucket>
  foreignLiveByConn: Map<string, SessionInfo[]>
  home: SessionInfo[]
} {
  const home: SessionInfo[] = []
  const byFolder = new Map<string, FolderRowsBucket>()
  const foreignLiveByConn = new Map<string, SessionInfo[]>()

  for (const session of live) {
    const connectionId = foreignOwner(session)

    if (!connectionId) {
      continue
    }

    if (activeForeignTrees.has(connectionId)) {
      const bucket = foreignLiveByConn.get(connectionId) ?? []
      bucket.push(session)
      foreignLiveByConn.set(connectionId, bucket)

      continue
    }

    const path = rowAnchor(session)

    if (!path) {
      home.push(session)
    } else {
      addFolderBucketRow(byFolder, connectionId, path, session)
    }
  }

  return { byFolder, foreignLiveByConn, home }
}

function collectGatewayHomeContribution(
  connectionId: string,
  foreignHome: SidebarProjectTree | undefined,
  liveDetached: SessionInfo[]
): ForeignHomeExtras {
  const knownHomeIds = new Set(foreignHome?.sessionIds ?? (foreignHome?.previewSessions ?? []).map(s => s.id))

  const newDetached = liveDetached.filter(
    s => !knownHomeIds.has(s.id) && (s._lineage_root_id == null || !knownHomeIds.has(s._lineage_root_id))
  )

  const seenHome = new Set<string>()

  const rows = [...liveDetached, ...(foreignHome?.previewSessions ?? [])].filter(s => {
    const key = sessionIdentityKey(connectionId, s)

    return !seenHome.has(key) && Boolean(seenHome.add(key))
  })

  const trueHomeCount = (foreignHome?.sessionCount ?? 0) + newDetached.length
  const sessionIds = [...knownHomeIds].filter(id => !rows.some(s => s.id === id))

  return {
    count: Math.max(0, trueHomeCount - rows.length),
    lastActive: foreignHome?.lastActive ?? 0,
    rows,
    sessionIds
  }
}

function buildOneForeignTreeNodes(
  connectionId: string,
  rawNodes: SidebarProjectTree[],
  liveForConn: SessionInfo[],
  byFolder: Map<string, FolderRowsBucket>,
  homeExtras: ForeignHomeExtras
): SidebarProjectTree[] {
  const foreignHome = rawNodes.find(node => node.isNoProject || node.id === NO_PROJECT_ID)

  const nonHomeNodes = rawNodes
    .filter(node => !node.isNoProject && node.id !== NO_PROJECT_ID)
    .map(node => mapForeignGatewayProjectNode(connectionId, node))

  const liveByNodeIndex = new Map<number, SessionInfo[]>()
  const liveDetached: SessionInfo[] = []

  for (const session of liveForConn) {
    const folder = rowAnchor(session)

    if (!folder) {
      liveDetached.push(session)

      continue
    }

    const matchIdx = findMatchingForeignNodeIndex(nonHomeNodes, session, folder)

    if (matchIdx >= 0) {
      const list = liveByNodeIndex.get(matchIdx) ?? []
      list.push(session)
      liveByNodeIndex.set(matchIdx, list)
    } else {
      addFolderBucketRow(byFolder, connectionId, folder, session)
    }
  }

  if (foreignHome || liveDetached.length) {
    const contrib = collectGatewayHomeContribution(connectionId, foreignHome, liveDetached)
    homeExtras.rows.push(...contrib.rows)
    homeExtras.count += contrib.count
    homeExtras.lastActive = Math.max(homeExtras.lastActive, contrib.lastActive)
    homeExtras.sessionIds.push(...contrib.sessionIds)
  }

  return nonHomeNodes.map((node, i) => mergeLiveIntoForeignNode(node, connectionId, liveByNodeIndex.get(i) ?? []))
}

function mergeForeignHomeIntoTree(
  tree: SidebarProjectTree[],
  homeExtras: ForeignHomeExtras,
  ownerOf: (s: SessionInfo) => string
): SidebarProjectTree[] {
  if (!homeExtras.rows.length && !homeExtras.count) {
    return tree
  }

  const applyExtras = (base: SidebarProjectTree): SidebarProjectTree => {
    const withRows = addToNode(base, homeExtras.rows, ownerOf)

    if (!homeExtras.count && !homeExtras.sessionIds.length && !homeExtras.lastActive) {
      return withRows
    }

    return {
      ...withRows,
      lastActive: Math.max(withRows.lastActive ?? 0, homeExtras.lastActive),
      sessionCount: withRows.sessionCount + homeExtras.count,
      sessionIds: homeExtras.sessionIds.length
        ? [...(withRows.sessionIds ?? []), ...homeExtras.sessionIds]
        : withRows.sessionIds
    }
  }

  const homeNode = tree.find(node => node.isNoProject)

  return homeNode
    ? tree.map(node => (node === homeNode ? applyExtras(node) : node))
    : [applyExtras({ id: NO_PROJECT_ID, isNoProject: true, label: '', path: null, repos: [], sessionCount: 0 }), ...tree]
}

function disambiguateAddedProjectLabels(
  next: SidebarProjectTree[],
  added: SidebarProjectTree[],
  gatewayLabel: (connectionId: string) => string
): SidebarProjectTree[] {
  const labelCount = new Map<string, number>()

  for (const node of [...next, ...added]) {
    if (!node.isNoProject) {
      labelCount.set(node.label, (labelCount.get(node.label) ?? 0) + 1)
    }
  }

  return [
    ...next,
    ...added.map(node =>
      (labelCount.get(node.label) ?? 0) > 1
        ? { ...node, label: `${node.label} · ${gatewayLabel(node.connectionId!)}` }
        : node
    )
  ]
}

/**
 * The primary `$projectTree` is served by the window's gateway, while `$foreignGatewayProjectTrees`
 * carries passive `/api/profiles/projects/tree` snapshots from other connected registry gateways.
 * Merge foreign gateways' real project trees directly (preserving projects beyond the 50-row flat
 * session page), falling back to session-derived `gatewayProjectNode` rows only for gateways with
 * no `/api/profiles/projects/tree` snapshot (e.g. older backends or unit tests passing `live` only).
 */
export function withGatewayProjectRows(
  tree: SidebarProjectTree[],
  live: SessionInfo[],
  foreignOwner: (session: SessionInfo) => null | string,
  gatewayLabel: (connectionId: string) => string,
  foreignTrees?: ReadonlyMap<string, SidebarProjectTree[]>
): SidebarProjectTree[] {
  const activeForeignTrees = collectActiveForeignTrees(foreignTrees, foreignOwner)
  const { byFolder, foreignLiveByConn, home } = partitionForeignSessions(live, foreignOwner, activeForeignTrees)
  const homeExtras: ForeignHomeExtras = { count: 0, lastActive: 0, rows: home, sessionIds: [] }
  const mappedForeignNodes: SidebarProjectTree[] = []

  for (const [connectionId, rawNodes] of activeForeignTrees) {
    const liveForConn = foreignLiveByConn.get(connectionId) ?? []
    mappedForeignNodes.push(...buildOneForeignTreeNodes(connectionId, rawNodes, liveForConn, byFolder, homeExtras))
  }

  if (!homeExtras.rows.length && !homeExtras.count && !mappedForeignNodes.length && !byFolder.size) {
    return tree
  }

  const next = mergeForeignHomeIntoTree(tree, homeExtras, session => foreignOwner(session) ?? '')

  const added = [
    ...mappedForeignNodes,
    ...[...byFolder.values()].map(({ connectionId, path, rows }) => gatewayProjectNode(connectionId, path, rows))
  ]

  return disambiguateAddedProjectLabels(next, added, gatewayLabel)
}

/** The route a new chat in `project` is created on: the owning gateway profile of a project that
 *  exists only on another gateway, else none (the window's own project tree decides). */
export function projectOwnerRoute(
  project: Pick<SidebarProjectTree, 'connectionId' | 'profile'>
): AgentProfileRoute | undefined {
  return project.connectionId
    ? { connectionId: project.connectionId, profile: project.profile || 'default' }
    : undefined
}

/** A project's "new session" handlers, carrying its owner route when another gateway owns it. */
export function ownedNewSessionHandlers(
  project: SidebarProjectTree,
  onNewSession?: (path: null | string, owner?: AgentProfileRoute) => void,
  onNewSessionSplit?: NewSessionSplitHandler
): { onNewSession?: (path: null | string) => void; onNewSessionSplit?: NewSessionSplitHandler } {
  const route = projectOwnerRoute(project)

  if (!route) {
    return { onNewSession, onNewSessionSplit }
  }

  return {
    onNewSession: onNewSession && (path => onNewSession(path, route)),
    onNewSessionSplit:
      onNewSessionSplit && ((dir, opts) => onNewSessionSplit(dir, { ...opts, profile: route.profile, route }))
  }
}

/**
 * The live rows an entered project may overlay: a project another gateway owns takes only that
 * gateway's rows, a window-gateway project only the window's, so a chat in the same folder on a
 * different machine never lists in both. Home holds every gateway's folder-less rows.
 */
export function rowsForProjectOwner(
  project: SidebarProjectTree,
  rows: SessionInfo[],
  foreignOwner: (session: SessionInfo) => null | string
): SessionInfo[] {
  if (project.isNoProject) {
    return rows
  }

  const owner = project.connectionId ?? null

  return rows.filter(session => foreignOwner(session) === owner)
}

/** The live rows the entered project overlays: its owner's rows (excluding rows
 *  authoritatively owned by another project, e.g. a nested child project under an
 *  umbrella folder) plus its overview previews. */
export function enteredProjectLiveRows(
  project: SidebarProjectTree | undefined,
  live: SessionInfo[],
  owners: { foreignOwner: (session: SessionInfo) => null | string; ownerKey: SessionOwnerKey },
  projectOwners?: ReadonlyMap<string, string>
): SessionInfo[] {
  if (!project) {
    return live
  }

  const scoped = rowsForProjectOwner(project, live, owners.foreignOwner).filter(session => {
    // `projectOwners` comes from the window gateway's `$projectTree` only, so
    // never match foreign-gateway rows against it (ids are only unique per gateway).
    if (!projectOwners?.size || owners.foreignOwner(session) !== null) {
      return true
    }

    const owner = ownerOf(projectOwners, session)

    return !owner || owner === project.id
  })

  return reconcileEnteredProjectSessions(scoped, project.previewSessions, owners.ownerKey)
}
