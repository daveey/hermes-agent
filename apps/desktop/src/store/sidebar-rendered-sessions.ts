import { atom } from 'nanostores'
import { useLayoutEffect, useRef } from 'react'

import type { SessionInfo } from '@/hermes'
import type { SessionStatusStripe } from '@/store/session-dot-state'

/** A committed sidebar row, not a candidate in the recent-page projection.
 * Mounts in project trees and expanded Background sections count too. Collapsed,
 * filtered and plugin-filtered rows do not. This is not viewport/intersection
 * telemetry: scroll position never changes whether an ask has a sidebar home.
 * Keep instances separate: the same qualified session can have two row mounts.
 */
export interface RenderedSidebarSession {
  session: SessionInfo
  stripe: null | SessionStatusStripe
}

export const $renderedSidebarSessions = atom<readonly RenderedSidebarSession[]>([])
const mounts = new Map<symbol, RenderedSidebarSession>()
let scheduled = false

// A commit can mount/unmount hundreds of rows. Publish its final registry once,
// without layout reads, timers, IPC, polling, or a render/coverage feedback loop.
const publish = (): void => {
  if (scheduled) { return }
  scheduled = true
  queueMicrotask(() => {
    scheduled = false
    $renderedSidebarSessions.set([...mounts.values()])
  })
}

export function useRenderedSidebarSession(session: SessionInfo, stripe: null | SessionStatusStripe): void {
  const token = useRef(Symbol('sidebar-row')).current

  useLayoutEffect(() => {
    mounts.set(token, { session, stripe })
    publish()
  }, [session, stripe, token])

  useLayoutEffect(() => () => {
    mounts.delete(token)
    publish()
  }, [token])
}
