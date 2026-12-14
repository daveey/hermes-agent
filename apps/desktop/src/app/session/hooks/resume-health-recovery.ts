import { hermesApiAs, resolveOwnerNow } from '@/api/client'
import { getSessionOwnerHint } from '@/store/session'

/** Probe only during an incident; one bounded request at a time. Skip the
 * resume backoff only after an observed failure followed by storage recovery. */
export function watchResumeHealth(sessionId: string, recovered: () => void): () => void {
  const owner = resolveOwnerNow(getSessionOwnerHint(sessionId))
  let stopped = false
  let failed = false
  let delay = 1000
  let timer: ReturnType<typeof setTimeout> | undefined

  const probe = async () => {
    let nextDelay = 1000

    try {
      // One owner-scoped persisted read proves both HTTP liveness and CP/storage
      // readiness. Allow for remote SSH RTT and moderate backend load.
      await hermesApiAs(owner, {
        path: `/api/sessions/${encodeURIComponent(sessionId)}/messages?limit=1&order=latest`,
        timeoutMs: 5000
      })

      if (failed && !stopped) {
        recovered()

        return
      }

      delay = 1000
    } catch {
      failed = true
      nextDelay = delay
      delay = Math.min(delay * 2, 8000)
    }

    if (!stopped) {timer = setTimeout(() => void probe(), nextDelay)}
  }

  void probe()

  return () => {
    stopped = true
    clearTimeout(timer)
  }
}
