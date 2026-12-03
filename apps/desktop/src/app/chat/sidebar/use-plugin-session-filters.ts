import { useStore } from '@nanostores/react'
import { useCallback, useEffect, useMemo } from 'react'

import { useContributions } from '@/contrib/react/use-contributions'
import type { SessionInfo } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $hiddenGatewayIds, sessionOnHiddenGateway } from '@/store/gateway-visibility'
import { $sidebarSessionsPrePlugin, applySessionFilters, SESSION_FILTER_AREA } from '@/store/session-filter'

/** Layers hidden-gateway exclusion and `sessions.filter` plugin contributions on top of
 *  ChatSidebar's core filter predicate, publishing the pre-plugin list for `useSidebarSessions`. */
export function usePluginSessionFilters(
  scopedSessions: SessionInfo[],
  coreMatches: (session: SessionInfo) => boolean,
  coreFiltersNarrow: boolean
) {
  const hiddenGatewayIds = useStore($hiddenGatewayIds)
  const gatewayRegistry = useStore($connectionsRegistry)
  const pluginFilters = useContributions(SESSION_FILTER_AREA)

  const matchesCoreAndGateway = useCallback(
    (session: SessionInfo) =>
      !sessionOnHiddenGateway(session, hiddenGatewayIds, gatewayRegistry) && coreMatches(session),
    [coreMatches, hiddenGatewayIds, gatewayRegistry]
  )

  const prePluginNarrow = coreFiltersNarrow || hiddenGatewayIds.length > 0

  const prePluginSessions = useMemo(
    () => (prePluginNarrow ? scopedSessions.filter(matchesCoreAndGateway) : scopedSessions),
    [matchesCoreAndGateway, prePluginNarrow, scopedSessions]
  )

  useEffect(() => {
    $sidebarSessionsPrePlugin.set(prePluginSessions)

    return () => {
      if ($sidebarSessionsPrePlugin.get() === prePluginSessions) {
        $sidebarSessionsPrePlugin.set([])
      }
    }
  }, [prePluginSessions])

  const sessionMatchesFilters = useCallback(
    (session: SessionInfo) => matchesCoreAndGateway(session) && applySessionFilters(session, pluginFilters),
    [matchesCoreAndGateway, pluginFilters]
  )

  const filtersNarrow = prePluginNarrow || pluginFilters.length > 0

  const visibleSessions = useMemo(
    () => (pluginFilters.length ? prePluginSessions.filter(s => applySessionFilters(s, pluginFilters)) : prePluginSessions),
    [pluginFilters, prePluginSessions]
  )

  return { filtersNarrow, sessionMatchesFilters, visibleSessions }
}
