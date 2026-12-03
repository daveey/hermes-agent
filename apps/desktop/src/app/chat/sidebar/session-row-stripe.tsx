import { useStore } from '@nanostores/react'
import { type CSSProperties, useEffect } from 'react'

import { Codicon } from '@/components/ui/codicon'
import { Tip } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { enSessionRowStatus } from '@/i18n/en_session_row_status'
import {
  canonicalOutcomeStatus,
  isCanonicalMutedOutcome,
  outcomeHasCrons,
  outcomeHasWatches,
  outcomeTooltip
} from '@/lib/session-outcome'
import { sessionStatusStripeColor } from '@/lib/session-status-stripe'
import { cn } from '@/lib/utils'
import {
  $blockedSessionIds,
  $muteWriteGuard,
  isFreshMuteWrite,
  isSessionParked,
  muteWriteFor,
  rememberParkRow
} from '@/store/session-blocked'
import type { SessionStatusStripe } from '@/store/session-dot-state'
import { useRenderedSidebarSession } from '@/store/sidebar-rendered-sessions'

import { allDeployWaits, DEPLOY_COLOUR } from './session-row-deploy'

/** Subscribe a rendered session surface to ⌘B park toggles and cache the row for lookup. */
export function useSessionParkSync(session: null | SessionInfo | undefined): void {
  useStore($blockedSessionIds)
  useStore($muteWriteGuard)

  useEffect(() => {
    if (session) {
      rememberParkRow(session)
    }
  }, [session])
}

/** Resolve a session's painted status stripe from its canonical backend outcome, mute flag, and needs_you asks. */
export function resolveSessionStripe(session: SessionInfo, live: boolean): {
  outcomePainted: boolean
  statusStripe: null | SessionStatusStripe
} {
  if (!live || session.archived) {
    return { outcomePainted: false, statusStripe: null }
  }

  if (isSessionParked(session.id, session)) {
    return { outcomePainted: Boolean(session.outcome), statusStripe: 'blocked' }
  }

  if ((session.needs_you?.length ?? 0) > 0) {
    return { outcomePainted: Boolean(session.outcome), statusStripe: 'stuck' }
  }

  const outcome =
    session.kanban_unknown && !['running', 'decision', 'muted'].includes(session.outcome?.status?.kind ?? '')
      ? undefined
      : session.outcome

  const write = muteWriteFor(session.id)

  if (isFreshMuteWrite(write) && !write.value && isCanonicalMutedOutcome(outcome)) {
    return { outcomePainted: true, statusStripe: write.priorStripe ?? null }
  }

  const canonical = canonicalOutcomeStatus(outcome)

  if (canonical.status === 'canonical') {
    return { outcomePainted: true, statusStripe: canonical.stripe }
  }

  return { outcomePainted: false, statusStripe: null }
}

function stripeGlyphs(statusStripe: SessionStatusStripe, outcome: SessionInfo['outcome']) {
  const doneCron = statusStripe === 'done' && outcomeHasCrons(outcome)
  const doneWatch = statusStripe === 'done' && outcomeHasWatches(outcome)
  const cardGlyph = statusStripe === 'waiting' || statusStripe === 'stalled'
  const externalGlyph = statusStripe === 'external' || statusStripe === 'external_down'
  const mainGlyph = doneCron ? 'sync' : cardGlyph ? 'project' : externalGlyph ? 'cloud' : null

  return { doneWatch, glyph: Boolean(mainGlyph || doneWatch), mainGlyph }
}

function stripeDeployStyle(session: SessionInfo, statusStripe: SessionStatusStripe): CSSProperties | undefined {
  return statusStripe === 'external' && allDeployWaits(session)
    ? ({ '--session-status-color': DEPLOY_COLOUR } as CSSProperties)
    : undefined
}

export interface SessionRowStatusStripeProps {
  outcomePainted: boolean
  session: SessionInfo
  statusStripe: null | SessionStatusStripe
}

/** Colored left status stripe (and glyph for waits/external/cron) on each sidebar session row. */
export function SessionRowStatusStripe({ outcomePainted, session, statusStripe }: SessionRowStatusStripeProps) {
  useRenderedSidebarSession(session, statusStripe)

  if (!statusStripe) {
    return null
  }

  const outcomeKind = outcomePainted ? session.outcome?.kind : undefined
  const tipText = outcomePainted && session.outcome ? outcomeTooltip(session.outcome, enSessionRowStatus) : null
  const { doneWatch, glyph, mainGlyph } = stripeGlyphs(statusStripe, session.outcome)

  return (
    <Tip label={tipText ? <span className="whitespace-pre-line">{tipText}</span> : null}>
      <span
        aria-hidden={tipText ? undefined : 'true'}
        aria-label={tipText ?? undefined}
        className={cn(
          glyph
            ? 'absolute top-1/2 -left-0.5 flex -translate-y-1/2 text-(--session-status-color)'
            : 'absolute top-1 bottom-1 left-0 w-[3px] rounded-full bg-(--session-status-color)',
          tipText ? 'pointer-events-auto' : 'pointer-events-none',
          sessionStatusStripeColor(statusStripe)
        )}
        data-outcome={outcomeKind}
        data-slot="session-status-stripe"
        data-status-stripe={statusStripe}
        role={tipText ? 'img' : undefined}
        style={stripeDeployStyle(session, statusStripe)}
      >
        {glyph && mainGlyph && <Codicon name={mainGlyph} size="0.5625rem" />}
        {doneWatch && (
          <span className="flex" data-testid="stripe-watch">
            <Codicon name="eye" size="0.5625rem" />
          </span>
        )}
      </span>
    </Tip>
  )
}
