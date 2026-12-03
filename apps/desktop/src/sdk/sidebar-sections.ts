import { useStore } from '@nanostores/react'

import { $renderedSidebarSessions, type RenderedSidebarSession } from '@/store/sidebar-rendered-sessions'

/** [daveey] Chrome for `SIDEBAR_SECTIONS_AREA` contributions. */
export {
  SidebarSection,
  type SidebarSectionProps,
  SidebarSectionRow,
  type SidebarSectionRowProps
} from '@/app/chat/sidebar/contributed-sections'
export { GatewayDeviceIcon } from '@/app/chat/sidebar/gateway-device-icon'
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
export { sessionHasOpenCards } from '@/store/session-filter'
export type { RenderedSidebarSession }

/** Read-only view of currently rendered sidebar session rows and their painted status stripes. */
export function useRenderedSidebarSessions(): readonly RenderedSidebarSession[] {
  return useStore($renderedSidebarSessions)
}
