import type { CSSProperties, ReactNode } from 'react'

import { sessionStatusStripeColor } from '@/lib/session-status-stripe'
import type { SessionInfo } from '@/types/hermes'

import { resolveSessionStripe, useSessionParkSync } from './sidebar/session-row-stripe'

interface SessionTabAccentProps {
  children: ReactNode
  session?: null | SessionInfo
  storedSessionId: null | string
}

/** Scope the PaneTab top accent color to the session's canonical status stripe. */
export function SessionTabAccent({ children, session }: SessionTabAccentProps) {
  useSessionParkSync(session)
  const { statusStripe } = session ? resolveSessionStripe(session, !session.archived) : { statusStripe: null }

  return (
    <span
      className={`contents ${sessionStatusStripeColor(statusStripe)}`}
      data-session-tab-accent={statusStripe ?? 'neutral'}
      style={{ '--pane-tab-active-accent': 'var(--session-status-color)' } as CSSProperties}
    >
      {children}
    </span>
  )
}
