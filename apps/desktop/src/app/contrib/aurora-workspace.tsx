import type { AuroraConnectionResult } from '@hermes/shared/gateway-events'
import { useStore } from '@nanostores/react'
import { type ReactNode, useEffect, useState } from 'react'

import { AuroraDrawer } from '@/components/aurora-drawer'
import type { AuroraClientOptions } from '@/lib/aurora-state'
import { isMissingRpcMethod } from '@/lib/gateway-rpc'
import { $activeConnectionId } from '@/store/connections'
import { $gateway } from '@/store/gateway'
import { $activeGatewayProfile } from '@/store/profile'
import { $gatewayState, $selectedStoredSessionId } from '@/store/session'

// Resolve only connection metadata through the authenticated gateway. Board reads,
// subscriptions and writes go directly to Aurora, never to the monolith's board API.
export function AuroraWorkspace({ children }: { children: ReactNode }) {
  const connectionId = useStore($activeConnectionId)
  const profile = useStore($activeGatewayProfile)
  const gateway = useStore($gateway)
  const gatewayState = useStore($gatewayState)
  const sessionId = useStore($selectedStoredSessionId)
  const scope = `${connectionId ?? ''}\0${profile}`

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">{children}</div>
      <AuroraWorkspaceDrawer
        gateway={gateway}
        gatewayState={gatewayState}
        key={`${scope}\0${gatewayState}`}
        profile={profile}
        sessionId={sessionId ?? undefined}
      />
    </div>
  )
}

interface DrawerProps {
  gateway: ReturnType<typeof $gateway.get>
  gatewayState: string
  profile: string
  sessionId?: string
}

function AuroraWorkspaceDrawer({ gateway, gatewayState, profile, sessionId }: DrawerProps) {
  const [resolved, setResolved] = useState<{
    gateway: DrawerProps['gateway']
    client: AuroraClientOptions | null
  } | null>(null)

  const client = resolved?.gateway === gateway ? resolved.client : null
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!gateway || gatewayState !== 'open') {
      return
    }

    let live = true
    void gateway.request<AuroraConnectionResult>('aurora.connection', { profile }).then(
      result => {
        if (live) {
          const connection = result.connection
          setResolved({
            gateway,
            client: connection ? { baseUrl: connection.base_url, token: connection.token } : null
          })
          setError(null)
        }
      },
      reason => {
        // Older, non-Aurora runtimes have no connection metadata method.
        if (live && !isMissingRpcMethod(reason)) {
          setError('Aurora connection unavailable')
        }
      }
    )

    return () => {
      live = false
    }
  }, [gateway, gatewayState, profile])

  if (!client && !error) {
    return null
  }

  return (
    <aside aria-label="Aurora" className="w-96 max-w-[50%] shrink-0 border-l border-border bg-background">
      {error ? (
        <div role="alert">{error}</div>
      ) : (
        <AuroraDrawer
          client={client}
          key={JSON.stringify([client?.baseUrl, client?.token, sessionId])}
          sessionId={sessionId}
        />
      )}
    </aside>
  )
}
