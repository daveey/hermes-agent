import { useStore } from '@nanostores/react'
import { useEffect, useMemo, useState } from 'react'

import { $apiRequestScope, hermesApi } from '@/api/client'
import {
  type BackendHealthHandshake,
  evaluateVersionHandshake,
  formatVersionMismatchMessage,
  type VersionMismatchInfo
} from '@/lib/protocol-handshake'
import { type ButterbarItem, useButterbar } from '@/store/butterbar'

const HANDSHAKE_POLL_MS = 60_000

/**
 * Registers a dismissible warning in the native Butterbar strip whenever the
 * connected Hub/backend reports a different ``api_protocol_version`` or
 * ``git_branch`` than this Desktop build.
 */
export function VersionMismatchBanner() {
  const scope = useStore($apiRequestScope)
  const connectionId = scope.connectionId
  const [mismatch, setMismatch] = useState<VersionMismatchInfo | null>(null)

  useEffect(() => {
    let cancelled = false
    let latestRequest = 0

    setMismatch(null)

    const check = async () => {
      const requestId = ++latestRequest

      try {
        const health = await hermesApi<BackendHealthHandshake>({
          path: '/api/health'
        })

        if (cancelled || requestId !== latestRequest) {
          return
        }

        setMismatch(evaluateVersionHandshake(health))
      } catch {
        // Offline / unreachable states are handled by the connection status UI.
      }
    }

    void check()

    const timer = window.setInterval(() => {
      void check()
    }, HANDSHAKE_POLL_MS)

    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [connectionId])

  const butterbarItem = useMemo<ButterbarItem | null>(() => {
    if (!mismatch) {
      return null
    }

    return {
      id: `version-mismatch::${connectionId ?? 'local'}::${mismatch.key}`,
      node: <span data-testid="version-mismatch-banner">{formatVersionMismatchMessage(mismatch)}</span>,
      closeable: true,
      tone: 'warn',
      priority: 50
    }
  }, [connectionId, mismatch])

  useButterbar(butterbarItem)

  return null
}
