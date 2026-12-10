import { withForegroundSessionResume } from '@/store/session-tail-prewarm'

import { $resumeReconnect, isTransientResumeError, reconnectResumeFailed } from './resume-latches'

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
      if (incident && $resumeReconnect.get() === incident) {
        $resumeReconnect.set(null)
      }
    }
  })
}
