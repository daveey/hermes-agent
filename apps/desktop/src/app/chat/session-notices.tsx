import { useEffect, useState } from 'react'

import { hermesApi } from '@/api/client'

export interface SessionNotice {
  event_id: number
  delivery_id: number
  session_id: string
  event_kind: 'card.completed' | 'card.review' | 'card.archived' | 'card.superseded'
  payload: Record<string, unknown>
}

interface NoticeScope {
  sessionId: string
  profile: string
  connectionId?: string
  includeLineage?: boolean
}

interface ReceiveReply {
  session_id: string
  profile_name: string
  materialized_count: number
  cursors: Record<string, number>
}

interface NoticePage {
  session_id: string
  profile_name: string
  notices: SessionNotice[]
  has_more: boolean
  next_delivery_id: number
}

interface SurfaceProps {
  gatewayOpen: boolean
  selectedSessionId: string | null
  routeSessionMismatch: boolean
  modelOptionsOwnerConnectionId?: string
  modelOptionsProfile?: string
  activeGatewayProfile: string
}

export function SessionNoticeSurface(props: SurfaceProps) {
  if (!props.gatewayOpen || !props.selectedSessionId || props.routeSessionMismatch) {
    return null
  }

  return <SessionNotices
    connectionId={props.modelOptionsOwnerConnectionId}
    profile={props.modelOptionsProfile || props.activeGatewayProfile}
    sessionId={props.selectedSessionId}
  />
}

const LIMIT = 200

/** Actual production receiving client, also callable by the composed CP fixture.
 * CP stores all custody. Every refresh rehydrates from 0: authorization/lineage
 * can expand to include older delivery IDs, even without a changed session ID.
 * No highwater or first-poll history classification is held by this process.
 */
export async function receiveNoticeProjection(scope: NoticeScope, current: () => boolean = () => true) {
  const { sessionId, profile, connectionId, includeLineage = true } = scope
  const base = `/api/sessions/${encodeURIComponent(sessionId)}/notices`
  const owner = { connectionId, profile }

  const verify = (reply: { session_id: string; profile_name: string }) => {
    if (reply.session_id !== sessionId || reply.profile_name !== profile) {
      throw new Error('notice_owner_mismatch')
    }
  }

  // A full batch may leave unreceived events. Do not mistake a single bounded
  // receive for a queue drain. Cancellation bounds ownership to this mount.
  while (current()) {
    const received = await hermesApi<ReceiveReply>({
      ...owner,
      path: `${base}/receive`,
      method: 'POST',
      body: { include_lineage: includeLineage, limit: LIMIT }
    })

    verify(received)

    if (received.materialized_count < LIMIT) {break}
  }

  const projection = new Map<number, SessionNotice>()
  let after = 0

  while (current()) {
    const page = await hermesApi<NoticePage>({
      ...owner,
      path: `${base}?include_lineage=${includeLineage}&limit=${LIMIT}&after_delivery_id=${after}`
    })

    verify(page)

    for (const row of page.notices) {projection.set(row.event_id, row)}

    if (!page.has_more) {break}

    if (page.next_delivery_id <= after) {throw new Error('notice_pagination_stalled')}
    after = page.next_delivery_id
  }

  return [...projection.values()].sort((a, b) => a.delivery_id - b.delivery_id)
}

/** Mounted by ChatView for primary and tiled sessions. This is a persistent
 * sideband view, not transcript messages, live toasts or OS alerts. React keys
 * are immutable source event IDs, so HTTP replay/upsert never adds a notice.
 */
export function SessionNotices({ sessionId, profile, connectionId, includeLineage = true }: NoticeScope) {
  const scopeKey = JSON.stringify([connectionId, profile, sessionId, includeLineage])

  const [state, setState] = useState<{ key: string; notices: SessionNotice[]; error?: string }>({
    key: scopeKey,
    notices: []
  })

  useEffect(() => {
    let stopped = false
    let timer: ReturnType<typeof setTimeout>

    const refresh = async () => {
      let terminalRefusal = false
      try {
        const notices = await receiveNoticeProjection(
          { sessionId, profile, connectionId, includeLineage },
          () => !stopped
        )

        if (!stopped) {setState({ key: scopeKey, notices })}
      } catch (error) {
        // Do not turn missing enrollment, transport or ownership refusal into
        // an empty successful feed. Nor display stale rows after revocation.
        const msg = String(error)
        if (
          msg.includes('notice_receiver_not_enrolled') ||
          msg.includes('notice_receiver_conflict') ||
          msg.includes('notice_receiver_requires_aurora') ||
          msg.includes('409')
        ) {
          terminalRefusal = true
        }
        if (!stopped) {setState({ key: scopeKey, notices: [], error: msg })}
      } finally {
        if (!stopped && !terminalRefusal)
          {timer = setTimeout(() => {
            void refresh()
          }, 15_000)}
      }
    }

    void refresh()

    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [connectionId, includeLineage, profile, scopeKey, sessionId])

  if (state.key !== scopeKey) {return null}

  if (state.error)
    {return (
      <aside className="px-4 text-xs text-(--ui-text-secondary)" data-notice-error>
        {state.error}
      </aside>
    )}

  if (!state.notices.length) {return null}

  return (
    <aside className="max-h-40 overflow-auto px-4 text-xs text-(--ui-text-secondary)" data-session-notices>
      <ul>
        {state.notices.map(notice => (
          <li data-event-id={notice.event_id} key={notice.event_id}>
            <details>
              <summary>
                {notice.event_kind} {String(notice.payload.title ?? notice.payload.card_id ?? '')}
              </summary>
              <pre className="whitespace-pre-wrap">{JSON.stringify(notice.payload, null, 2)}</pre>
            </details>
          </li>
        ))}
      </ul>
    </aside>
  )
}
