import { useStore } from '@nanostores/react'

import type { SessionInfo } from '@/hermes'
import { $sidebarSessionsPrePlugin } from '@/store/session-filter'
import { $renderedSidebarSessions, type RenderedSidebarSession } from '@/store/sidebar-rendered-sessions'

/** [daveey] Chrome for `SIDEBAR_SECTIONS_AREA` / `SIDEBAR_SECTIONS_TOP_AREA` contributions. */
export {
  SidebarSection,
  type SidebarSectionProps,
  SidebarSectionRow,
  type SidebarSectionRowProps
} from '@/app/chat/sidebar/contributed-sections'
export { GatewayDeviceIcon } from '@/app/chat/sidebar/gateway-device-icon'
export { SIDEBAR_SECTIONS_TOP_AREA } from '@/app/routes'
export {
  CARD_COUNT_CATEGORIES,
  type CardCountCategory,
  type CardCountItem,
  CardCountSquare,
  CardCountSquares
} from '@/components/ui/card-count-squares'
export {
  executionIdentityKey,
  projectExecutionObservation,
  selectExecutionObservation,
  summarizeExecutionObservations
} from '@/lib/execution-observations'
export { SESSION_FILTER_AREA, type SessionFilterContribution, sessionHasOpenCards } from '@/store/session-filter'
export type { RenderedSidebarSession }

/** Sessions after core sidebar filters, before `sessions.filter` plugin contributions. */
export function useSidebarSessions(): readonly SessionInfo[] {
  return useStore($sidebarSessionsPrePlugin)
}

/** Read-only view of currently rendered sidebar session rows and their painted status stripes. */
export function useRenderedSidebarSessions(): readonly RenderedSidebarSession[] {
  return useStore($renderedSidebarSessions)
}
