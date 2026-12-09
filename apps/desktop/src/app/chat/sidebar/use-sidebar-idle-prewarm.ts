import { useEffect, useMemo } from 'react'

import type { SessionInfo } from '@/hermes'
import {
  cancelIdlePrewarm,
  IDLE_PREWARM_MAX_SESSIONS,
  scheduleIdlePrewarm
} from '@/store/session-tail-prewarm'

interface UseSidebarIdlePrewarmOptions {
  displayAgentSessions: readonly SessionInfo[]
  gatewayReady: boolean
  pinnedSessions: readonly SessionInfo[]
  sessionsLoading: boolean
}

/** Bounded serial idle pre-warming for the top visible sidebar sessions so
 *  clicking a recent or pinned chat paints its tail immediately from cache. */
export function useSidebarIdlePrewarm({
  displayAgentSessions,
  gatewayReady,
  pinnedSessions,
  sessionsLoading
}: UseSidebarIdlePrewarmOptions): void {
  const topPrewarmSessions = useMemo(() => {
    const seen = new Set<string>()
    const top: SessionInfo[] = []

    for (const list of [pinnedSessions, displayAgentSessions]) {
      for (const session of list) {
        if (top.length >= IDLE_PREWARM_MAX_SESSIONS) {
          return top
        }

        if (!session.id || seen.has(session.id)) {
          continue
        }

        seen.add(session.id)
        top.push(session)
      }
    }

    return top
  }, [displayAgentSessions, pinnedSessions])

  useEffect(() => {
    if (!gatewayReady || sessionsLoading || topPrewarmSessions.length === 0) {
      cancelIdlePrewarm()

      return
    }

    return scheduleIdlePrewarm(topPrewarmSessions)
  }, [gatewayReady, sessionsLoading, topPrewarmSessions])
}
