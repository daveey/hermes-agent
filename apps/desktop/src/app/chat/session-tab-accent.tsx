import type { CSSProperties, ReactNode } from 'react'

import { resolveOptimisticParkStatus } from '@/lib/optimistic-park-status'
import { sessionStatusStripeColor } from '@/lib/session-status-stripe'
import { useFreshMuteWrite } from '@/lib/use-session-parked'
import { useCommittedStripe } from '@/store/committed-stripe-report'
import { useSessionNeedsYou } from '@/store/session-needs-you'
import type { SessionInfo } from '@/types/hermes'

interface SessionTabAccentProps {
  children: ReactNode
  session?: null | SessionInfo
  storedSessionId: null | string
}

/** Scope the existing PaneTab accent to session tabs only; draft/running tabs
 *  use neutral grey while non-session tabs keep the theme-primary fallback. */
export function SessionTabAccent({ children, session, storedSessionId }: SessionTabAccentProps) {
  const id = session?.id ?? storedSessionId
  const muteWrite = useFreshMuteWrite(session?.archived ? null : id)
  const needsYou = useSessionNeedsYou(session?.archived ? null : session, session?.archived ? null : id)

  const resolved = session?.archived
    ? { localOverride: null, outcomePainted: false, parkPending: false, stripe: null }
    : resolveOptimisticParkStatus(session?.outcome, muteWrite, undefined, undefined, needsYou !== null)

  const stripe = resolved.stripe
  const reports = Boolean(session) && !session?.archived

  useCommittedStripe(
    { connection_id: session?.connection_id, id: id ?? '', profile: session?.profile },
    session?.outcome,
    'tab',
    stripe,
    reports,
    resolved.localOverride
  )

  return (
    <span
      className={`contents ${sessionStatusStripeColor(stripe)}`}
      data-session-tab-accent={stripe ?? 'neutral'}
      style={{ '--pane-tab-active-accent': 'var(--session-status-color)' } as CSSProperties}
    >
      {children}
    </span>
  )
}
