import { setResumeReattachSessionId } from '@/store/session'
import { withForegroundSessionResume } from '@/store/session-tail-prewarm'

import { $resumeReconnect, isTransientResumeError, reconnectResumeFailed } from './resume-latches'

// Bound silent loading independently of the socket's much longer close timeout.
export const RESUME_STALL_MS = 6_000

/** Keep one incident across attempts; only its own completion may dismiss it. */
export function trackResumeSession<A extends [string, ...unknown[]], R>(
  resume: (...args: A) => Promise<R>,
  captureCurrent: (sessionId: string) => () => boolean
): (...args: A) => Promise<R | undefined> {
  return withForegroundSessionResume(async (...args: A) => {
    const sessionId = args[0]
    const isCurrent = captureCurrent(sessionId)
    const previous = $resumeReconnect.get()
    const incident = previous?.sessionId === sessionId ? { ...previous, attempting: true, retryAt: null } : null

    if (incident) {
      $resumeReconnect.set(incident)
    }

    let stalledIncident: ReturnType<typeof $resumeReconnect.get> = null

    const stallTimer = setTimeout(() => {
      if (isCurrent()) {
        reconnectResumeFailed(sessionId)
        stalledIncident = $resumeReconnect.get()
      }
    }, RESUME_STALL_MS)

    try {
      return await resume(...args)
    } catch (error) {
      if (!isTransientResumeError(error)) {
        throw error
      }

      if (isCurrent()) {
        reconnectResumeFailed(sessionId)
      }
    } finally {
      clearTimeout(stallTimer)

      if (
        (incident && $resumeReconnect.get() === incident) ||
        (stalledIncident && isCurrent() && $resumeReconnect.get() === stalledIncident)
      ) {
        $resumeReconnect.set(null)
        setResumeReattachSessionId(current => (current === sessionId ? null : current))
      }
    }
  })
}
