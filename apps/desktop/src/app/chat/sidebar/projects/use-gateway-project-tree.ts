import { useStore } from '@nanostores/react'
import { useEffect, useMemo } from 'react'

import type { DesktopConnectionsRegistry } from '@/global'
import { useI18n } from '@/i18n'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $activeConnectionId } from '@/store/connections'
import {
  $gatewayProjectLooks,
  folderKey,
  gatewayRouteKey,
  loadGatewayProjectLooks
} from '@/store/gateway-project-looks'
import { $profiles, $profileScope, type AgentProfileRoute, ALL_PROFILES } from '@/store/profile'
import { $foreignGatewayProjectTrees } from '@/store/projects'
import type { SessionInfo } from '@/types/hermes'

import { gatewayLabel } from '../gateway-group-model'

import { projectOwnerRoute, withGatewayProjectRows } from './gateway-project-rows'
import type { SessionOwnerKey, SidebarProjectTree } from './workspace-groups'

export interface SessionOwners {
  /** The gateway owning a row when it is not the window's (whose tree files its own rows). */
  foreignOwner: (session: SessionInfo) => null | string
  /** A row's owning (gateway, profile): rows of two owners never merge under one session id. */
  ownerKey: SessionOwnerKey
}

const profileOf = (session: SessionInfo): string => (session.profile || '').trim() || 'default'

/** Who owns each sidebar row, resolved the way session routing resolves it. */
export function useSessionOwners(): SessionOwners {
  const registry = useStore($connectionsRegistry)
  const activeConnectionId = useStore($activeConnectionId)

  return useMemo(() => {
    // A bare row is the registry primary's, the owner routing resolves it to.
    const ownerOf = (connectionId: null | string | undefined) => connectionId?.trim() || registry?.primary || ''
    const treeOwner = ownerOf(activeConnectionId)

    return {
      foreignOwner: session => {
        const owner = registry ? ownerOf(session.connection_id) : ''

        return owner && owner !== treeOwner ? owner : null
      },
      ownerKey: session => JSON.stringify([ownerOf(session.connection_id), profileOf(session)])
    }
  }, [registry, activeConnectionId])
}

function hasMultipleVisibleRegistryConnections(registry: DesktopConnectionsRegistry | null): boolean {
  let visible = 0

  for (const entry of registry?.connections ?? []) {
    if (!(entry as { hidden?: boolean }).hidden) {
      visible += 1

      if (visible > 1) {
        return true
      }
    }
  }

  return false
}

/** The window gateway's project tree plus the rows other gateways own (`withGatewayProjectRows`),
 *  and the row ownership it was filed by. */
export function useGatewayProjectTree(
  tree: SidebarProjectTree[],
  live: SessionInfo[]
): { owners: SessionOwners; ownerKey: SessionOwnerKey; tree: SidebarProjectTree[] } {
  const { t } = useI18n()
  const registry = useStore($connectionsRegistry)
  const profileScope = useStore($profileScope)
  const profiles = useStore($profiles)
  const owners = useSessionOwners()
  const localLabel = t.settings.gateway.webappHostTitle

  const looks = useStore($gatewayProjectLooks)
  const foreignTrees = useStore($foreignGatewayProjectTrees)

  const showForeignTrees =
    profileScope === ALL_PROFILES && (profiles.length > 1 || hasMultipleVisibleRegistryConnections(registry))

  const merged = useMemo(() => {
    if (!registry) {
      return tree
    }

    return withGatewayProjectRows(
      tree,
      live,
      owners.foreignOwner,
      connectionId => gatewayLabel(connectionId, registry, localLabel),
      showForeignTrees ? foreignTrees : undefined
    )
  }, [tree, live, registry, owners, localLabel, foreignTrees, showForeignTrees])

  // Each owner's project looks, read once per (gateway, profile) its projects here come from, and
  // only over a socket already open to it: a render that finds none retries on the next render.
  const ownerRoutes = useMemo(() => {
    const routes = new Map<string, AgentProfileRoute>()

    for (const node of merged) {
      const route = projectOwnerRoute(node)

      if (route) {
        routes.set(gatewayRouteKey(route), route)
      }
    }

    return [...routes.values()]
  }, [merged])

  useEffect(() => loadGatewayProjectLooks(ownerRoutes))

  const themed = useMemo(
    () =>
      merged.map(node => {
        const route = projectOwnerRoute(node)
        const look = route && node.path ? looks[gatewayRouteKey(route)]?.[folderKey(node.path)] : undefined

        return look ? { ...node, color: look.color, icon: look.icon } : node
      }),
    [merged, looks]
  )

  return { owners, ownerKey: owners.ownerKey, tree: themed }
}
