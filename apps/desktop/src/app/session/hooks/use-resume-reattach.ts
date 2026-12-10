import { useStore } from '@nanostores/react'
import { type MutableRefObject, useEffect, useRef } from 'react'

import { $gatewayReadyAt } from '@/store/live-sync'
import { dismissNotification } from '@/store/notifications'
import { $resumeReattachSessionId } from '@/store/session'

import { watchResumeHealth } from './resume-health-recovery'
import {
  $resumeReconnect,
  MAX_RESUME_RETRIES,
  type ResumeAttemptOptions,
  resumeFailedToastId,
  resumeRetryDelayMs
} from './use-session-actions/resume-latches'

interface ResumeReattachOptions {
  activeSessionId: string | null
  activeSessionIdRef: MutableRefObject<string | null>
  creatingSessionRef: MutableRefObject<boolean>
  currentView: string
  gatewayState: string | undefined
  resumeSession: (
    sessionId: string,
    focus: boolean,
    ownerRoute?: undefined,
    options?: ResumeAttemptOptions
  ) => Promise<unknown>
  routedSessionId: string | null
  selectedStoredSessionIdRef: MutableRefObject<string | null>
}

/**
 * Re-attach a routed chat whose resume RPC failed while the REST fallback
 * still painted its history ($resumeReattachSessionId). The window reads fine
 * but is bound to no runtime, and nothing else resumes it: the route, the
 * selection and the gateway are all unchanged. A turn still running there then
 * never streams its reply in, and the view keeps "Result unavailable" for good.
 * Retries back off and stop after MAX_RESUME_RETRIES; the history stays on
 * screen either way, and a reconnect or reselect resumes it as before. They
 * are quiet: no app-wide toast wipe, no repeat "Resume failed" (resume-latches).
 */
export function useResumeReattach({
  activeSessionId,
  activeSessionIdRef,
  creatingSessionRef,
  currentView,
  gatewayState,
  resumeSession,
  routedSessionId,
  selectedStoredSessionIdRef
}: ResumeReattachOptions): void {
  const reattachSessionId = useStore($resumeReattachSessionId)
  const reconnect = useStore($resumeReconnect)
  const attemptsRef = useRef<{ count: number; sessionId: null | string }>({ count: 0, sessionId: null })

  useEffect(() => {
    if (!reconnect || reconnect.sessionId !== routedSessionId || currentView !== 'chat' || reconnect.attempting) {
      return
    }

    const sessionId = reconnect.sessionId
    let dispatched = false

    const retry = () => {
      if (
        dispatched ||
        $resumeReconnect.get() !== reconnect ||
        creatingSessionRef.current ||
        selectedStoredSessionIdRef.current !== sessionId
      ) {
        return
      }

      dispatched = true
      void resumeSession(sessionId, true, undefined, { reattach: true })
    }

    // Unlike permanent failures, outages keep retrying at the capped delay.
    // Deadlines survive unrelated renders; a readiness/online signal skips
    // the wait. The resume itself owns the in-flight latch and next deadline.
    const timer = setTimeout(retry, Math.max(0, (reconnect.retryAt ?? Date.now()) - Date.now()))
    const unlistenReady = $gatewayReadyAt.listen(retry)
    const unlistenHealth = watchResumeHealth(sessionId, retry)
    window.addEventListener('online', retry)

    return () => {
      clearTimeout(timer)
      unlistenReady()
      unlistenHealth()
      window.removeEventListener('online', retry)
    }
  }, [
    activeSessionIdRef,
    creatingSessionRef,
    currentView,
    reconnect,
    resumeSession,
    routedSessionId,
    selectedStoredSessionIdRef
  ])

  useEffect(() => {
    const attempts = attemptsRef.current

    // A retry re-attached: the incident's "Resume failed" toast is stale now
    // (retries no longer clear the app's toasts on entry).
    if (activeSessionId && routedSessionId && attempts.count > 0 && attempts.sessionId === routedSessionId) {
      dismissNotification(resumeFailedToastId(routedSessionId))
    }

    // A bound runtime (or another chat) starts the next detach on a fresh cycle.
    if (activeSessionId || attempts.sessionId !== routedSessionId) {
      attempts.sessionId = routedSessionId
      attempts.count = 0
    }

    if (
      reconnect?.sessionId === routedSessionId ||
      currentView !== 'chat' ||
      gatewayState !== 'open' ||
      !routedSessionId ||
      reattachSessionId !== routedSessionId ||
      attempts.count >= MAX_RESUME_RETRIES
    ) {
      return
    }

    const sessionId = routedSessionId

    const timer = setTimeout(() => {
      // The resume may have landed, or the user moved on, while we waited.
      if (
        creatingSessionRef.current ||
        selectedStoredSessionIdRef.current !== sessionId ||
        activeSessionIdRef.current !== null
      ) {
        return
      }

      attempts.count += 1
      void resumeSession(sessionId, true, undefined, { reattach: true })
    }, resumeRetryDelayMs(attempts.count))

    return () => clearTimeout(timer)
  }, [
    activeSessionId,
    activeSessionIdRef,
    creatingSessionRef,
    currentView,
    gatewayState,
    reattachSessionId,
    reconnect,
    resumeSession,
    routedSessionId,
    selectedStoredSessionIdRef
  ])
}
