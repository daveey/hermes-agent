import { hermesApiAs, resolveOwnerNow } from '@/api/client'
import { getSessionOwnerHint } from '@/store/session'

/** Probe only during an incident; one bounded request at a time. A healthy
 * gateway alone isn't CP recovery: skip backoff only after an observed failure. */
export function watchResumeHealth(sessionId: string, recovered: () => void): () => void {
  const owner = resolveOwnerNow(getSessionOwnerHint(sessionId))
  let stopped = false
  let failed = false
  let timer: ReturnType<typeof setTimeout> | undefined

  const probe = async () => {
    try {
      const health = await hermesApiAs<{ status?: string }>(owner, { path: '/v1/health', timeoutMs: 1500 })

      if (health.status === 'unhealthy' || health.status === 'degraded') {
        failed = true
      } else {
        // /v1/health is gateway liveness, not CP/storage readiness. Verify a
        // bounded, owner-scoped persisted read before declaring recovery.
        await hermesApiAs(owner, {
          path: `/api/sessions/${encodeURIComponent(sessionId)}/messages?limit=1&order=latest`,
          timeoutMs: 1500
        })

        if (failed && !stopped) {
          recovered()

          return
        }
      }
    } catch {
      failed = true
    }

    if (!stopped) {timer = setTimeout(() => void probe(), 1000)}
  }

  void probe()

  return () => {
    stopped = true
    clearTimeout(timer)
  }
}
