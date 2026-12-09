import type { AuroraConnectionResult } from '@hermes/shared/gateway-events'
import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router'

import { sessionRoute } from '@/app/routes'
import type { HermesGateway } from '@/hermes'
import { useI18n } from '@/i18n'
import { fetchAuroraCard } from '@/lib/aurora-state'
import { $activeGatewayProfile } from '@/store/profile'
import { cardIdForWorkingSession, useStoredTranscriptReadOnly } from '@/store/read-only-transcript'
import { $connection, $gatewayState, setSessionOwnerHint } from '@/store/session'
import { isSessionOwnerRoute, requestForSessionProfile } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

interface Props {
  gateway: HermesGateway | null
  storedSessionId: null | string
}

/** Offer the card's actual owning chat, not a title/recency guess at a lane. */
export function CardLaneChatAction({ gateway, storedSessionId }: Props) {
  const navigate = useNavigate()
  const { t } = useI18n()
  const profile = useStore($activeGatewayProfile)
  const connection = useStore($connection)
  const gatewayState = useStore($gatewayState)
  const readOnly = useStoredTranscriptReadOnly(storedSessionId)
  const cardId = readOnly ? cardIdForWorkingSession(storedSessionId) : null
  const scopeKey = JSON.stringify([storedSessionId, connection?.connectionId, profile])
  const [target, setTarget] = useState<{ scopeKey: string; id: string; owner: ReturnType<typeof knownOwnerForSession> } | null>(null)

  useEffect(() => {
    if (!cardId || !gateway || gatewayState !== 'open' || !storedSessionId) {
      return
    }

    const owner = knownOwnerForSession(storedSessionId)

    if (!isSessionOwnerRoute(owner) || !owner.connectionId.trim() || !(owner.targetProfile ?? owner.profile).trim()) {
      return
    }

    const controller = new AbortController()
    let live = true

    void (async () => {
      const result = await requestForSessionProfile<AuroraConnectionResult>(
        owner,
        (method, params, timeout) => gateway.request(method, params, timeout),
        'aurora.connection',
        { profile: typeof owner === 'string' ? owner : owner?.targetProfile ?? owner?.profile ?? profile }
      )
      const metadata = result.connection

      if (!metadata || !live) {
        return
      }

      const card = await fetchAuroraCard({ baseUrl: metadata.base_url, token: metadata.token }, cardId, controller.signal)
      const id = card?.owning_session_id

      if (live && card?.id === cardId && id && !cardIdForWorkingSession(id) && id !== storedSessionId) {
        setTarget({ scopeKey, id, owner })
      }
    })().catch(() => {
      // Optional navigation: unavailable metadata never blocks steering or guesses another chat.
      if (live) {
        setTarget(null)
      }
    })

    return () => {
      live = false
      controller.abort()
    }
  }, [cardId, gateway, gatewayState, profile, scopeKey, storedSessionId])

  if (!cardId || target?.scopeKey !== scopeKey) {
    return null
  }

  return (
    <button
      className="pointer-events-auto ml-auto shrink-0 rounded px-2 py-1 text-xs text-muted-foreground hover:bg-accent [-webkit-app-region:no-drag]"
      onClick={() => {
        if (target.owner && typeof target.owner === 'object') {
          setSessionOwnerHint(target.id, target.owner)
        }
        navigate(sessionRoute(target.id))
      }}
      type="button"
    >
      {t.desktop.discussInLaneChat}
    </button>
  )
}
