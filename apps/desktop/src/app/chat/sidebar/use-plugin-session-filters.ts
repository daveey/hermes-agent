import { useStore } from '@nanostores/react'
import { useCallback, useEffect, useMemo } from 'react'

import type { SessionInfo } from '@/hermes'
import { $connectionsRegistry } from '@/store/connection-registry-state'
import { $hiddenGatewayIds, sessionOnHiddenGateway } from '@/store/gateway-visibility'
import { $cardNoCardsFilter, $cardStatusFilter, $sidebarSessionsPreCardFilter } from '@/store/session-filter'

import { sessionMatchesCardFilter } from './session-status-filter-strip'

/** Layers hidden-gateway exclusion and core card-status tab-strip filters on top of
 *  ChatSidebar's core filter predicate, publishing the pre-card-filter list for
 *  `SessionStatusFilterStrip`. */
export function usePluginSessionFilters(
  scopedSessions: SessionInfo[],
  coreMatches: (session: SessionInfo) => boolean,
  coreFiltersNarrow: boolean
) {
  const hiddenGatewayIds = useStore($hiddenGatewayIds)
  const gatewayRegistry = useStore($connectionsRegistry)
  const cardStatuses = useStore($cardStatusFilter)
  const cardNoCards = useStore($cardNoCardsFilter)
  const cardFilterActive = cardStatuses.length > 0 || cardNoCards

  const matchesCoreAndGateway = useCallback(
    (session: SessionInfo) =>
      !sessionOnHiddenGateway(session, hiddenGatewayIds, gatewayRegistry) && coreMatches(session),
    [coreMatches, hiddenGatewayIds, gatewayRegistry]
  )

  const preCardNarrow = coreFiltersNarrow || hiddenGatewayIds.length > 0

  const preCardSessions = useMemo(
    () => (preCardNarrow ? scopedSessions.filter(matchesCoreAndGateway) : scopedSessions),
    [matchesCoreAndGateway, preCardNarrow, scopedSessions]
  )

  useEffect(() => {
    $sidebarSessionsPreCardFilter.set(preCardSessions)

    return () => {
      if ($sidebarSessionsPreCardFilter.get() === preCardSessions) {
        $sidebarSessionsPreCardFilter.set([])
      }
    }
  }, [preCardSessions])

  const sessionMatchesFilters = useCallback(
    (session: SessionInfo) =>
      matchesCoreAndGateway(session) && sessionMatchesCardFilter(session, cardStatuses, cardNoCards),
    [cardNoCards, cardStatuses, matchesCoreAndGateway]
  )

  const filtersNarrow = preCardNarrow || cardFilterActive

  const visibleSessions = useMemo(
    () =>
      cardFilterActive
        ? preCardSessions.filter(s => sessionMatchesCardFilter(s, cardStatuses, cardNoCards))
        : preCardSessions,
    [cardFilterActive, cardNoCards, cardStatuses, preCardSessions]
  )

  return { filtersNarrow, sessionMatchesFilters, visibleSessions }
}
