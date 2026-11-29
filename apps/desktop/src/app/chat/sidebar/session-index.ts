import { useMemo } from 'react'

import { canonicalGatewayOf, SessionOwnerSet } from '@/lib/session-owner-identity'
import { projectTreeSessionRows } from '@/store/project-tree'
import type { SessionInfo } from '@/types/hermes'

import { filterSessionsByProfileScope } from './profile-scope'
import type { SidebarProjectTree } from './projects/workspace-groups'

/**
 * Index sessions by every id a pin might be stored under.
 *
 * The sidebar fetches recents, cron, messaging, and a structural project tree.
 * Any loaded row can be pinned, so all must be indexed or Pinned can't
 * resolve the pin to a row. A pinned session is also filtered out of its own
 * section, so failing to index it doesn't merely misplace the row: it removes
 * the session from the sidebar entirely.
 *
 * Each session is keyed under both its live id and its lineage root, so a pin
 * stored before an auto-compression still resolves to the live continuation
 * tip. Recents are indexed last and win a direct id collision.
 */
export function buildSessionByAnyId(
  visibleSessions: SessionInfo[],
  cronSessions: SessionInfo[],
  messagingSessions: SessionInfo[],
  projectTree: readonly SidebarProjectTree[] = [],
  treeVisibility?: { profileScope: string; matches: (session: SessionInfo) => boolean }
): Map<string, SessionInfo> {
  const map = new Map<string, SessionInfo>()

  const treeRows = projectTreeSessionRows(projectTree)

  const visibleTreeRows = treeVisibility
    ? filterSessionsByProfileScope(treeRows, treeVisibility.profileScope).filter(treeVisibility.matches)
    : treeRows

  const rows = [...visibleTreeRows, ...cronSessions, ...messagingSessions, ...visibleSessions]

  for (const session of rows) {
    map.set(session.id, session)

    // Reserved exact-owner lookup (`<canonical gateway>\0<id>`); no current pin writer emits it.
    // Bare ids remain the persisted format and legacy fallback.
    const owner = canonicalGatewayOf(session)

    if (owner) {
      map.set(`${owner}\0${session.id}`, session)
    }
  }

  // Exact ids win over aliases; among aliases fresher slices outrank the tree.
  for (const session of rows.toReversed()) {
    if (session._lineage_root_id && !map.has(session._lineage_root_id)) {
      map.set(session._lineage_root_id, session)
    }
  }

  return map
}

/**
 * Resolve the Pinned section's rows: the locally stored pin ids first (in the
 * user's hand-picked order), then any row the SERVER flags `pinned` that the
 * local set doesn't know about yet.
 *
 * The local set (`$pinnedSessionIds` in localStorage) is a UI-ordering hint,
 * not the source of truth — `sessions.pinned` in the backend's state.db is.
 * When the two disagree (cold localStorage after a reload, a pin made from
 * another client, a persist that never landed), every other sidebar list
 * filters the session out as "pinned" while the Pinned section — resolving
 * only local ids — renders empty, so the conversation vanishes from the
 * sidebar entirely (#85969). Falling back to the row flag keeps the invariant:
 * a session the backend says is pinned is always reachable from the Pinned
 * section, whatever the local cache holds. For a row the pin set's own gateway
 * owns, session-pin-sync then adopts the pin into the local set on its next
 * reconcile, restoring ordering control; another gateway's row (kept or still
 * painted after a pick) is never adopted and stays a server-only pin.
 *
 * `unconfirmedPinWrites` is that same module's fence, and the fallback has to
 * respect it. Unpinning drops the id from the local set immediately, but the
 * loaded row keeps saying `pinned: true` until a page issued after the PATCH
 * lands — so an unfenced fallback reads the user's own unpin as a foreign pin
 * and parks the session at the bottom of Pinned for a refresh cycle before it
 * finally moves to Sessions.
 */
export function resolvePinnedSessions(
  pinnedSessionIds: readonly string[],
  sessionByAnyId: Map<string, SessionInfo>,
  allSessions: readonly SessionInfo[],
  unconfirmedPinWrites: ReadonlySet<string>
): SessionInfo[] {
  // Owner-aware: the same stored id served by two canonical gateways is two pinned rows.
  const seen = new SessionOwnerSet()
  const out: SessionInfo[] = []

  for (const pinId of pinnedSessionIds) {
    const session = sessionByAnyId.get(pinId)

    if (session && !seen.has('', session.id, session)) {
      seen.add('', session.id, session)
      out.push(session)
    }
  }

  for (const session of allSessions) {
    if (session.pinned !== true || seen.has('', session.id, session)) {
      continue
    }

    // A pin write of ours the row predates — under either identity, since the
    // fence is keyed on the durable id and the row may surface as its tip.
    if (
      unconfirmedPinWrites.has(session.id) ||
      (session._lineage_root_id != null && unconfirmedPinWrites.has(session._lineage_root_id))
    ) {
      continue
    }

    seen.add('', session.id, session)
    out.push(session)
  }

  return out
}

export { useOfflineFallback } from './use-offline-fallback'

/** Hide only conversations actually reachable in Pinned, under either identity. */
function pinnedIdentities(sessions: readonly SessionInfo[]): Set<string> {
  const ids = new Set<string>()

  for (const session of sessions) {
    ids.add(session.id)

    if (session._lineage_root_id) {
      ids.add(session._lineage_root_id)
    }
  }

  return ids
}

/** Tree fallback obeys the same scope and visibility policy as the recents slice. */
function useSessionPinIndex(
  sessions: SessionInfo[],
  cron: SessionInfo[],
  messaging: SessionInfo[],
  tree: readonly SidebarProjectTree[],
  profileScope: string,
  matches: (session: SessionInfo) => boolean
) {
  return useMemo(
    () => buildSessionByAnyId(sessions, cron, messaging, tree, { profileScope, matches }),
    [sessions, cron, messaging, tree, profileScope, matches]
  )
}

export const sessionPinIndex = {
  build: buildSessionByAnyId,
  identities: pinnedIdentities,
  useIndex: useSessionPinIndex
}
