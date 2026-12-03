import { useStore } from '@nanostores/react'
import { type ReactNode, useContext, useEffect, useMemo, useState } from 'react'

import { CardCountSquare } from '@/components/ui/card-count-squares'
import { Tip } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { useI18n } from '@/i18n'
import { enSessionRowStatus } from '@/i18n/en_session_row_status'
import { deriveExternalVisual } from '@/lib/external-run'
import { cn } from '@/lib/utils'
import { isWaitKind, ORANGE_OVER, type WaitEta, type WaitReadout, waitReadout } from '@/lib/wait-eta'
import { $kanbanObservationTick, hasFreshKanbanObservation } from '@/store/kanban-observation'
import type { SessionStatusStripe } from '@/store/session-dot-state'
import { sidebarCardWork } from '@/store/sidebar-card-work'

import { CardCountsContext } from './card-counts-context'
import { SessionRowCardTimers } from './session-row-card-timers'
import { DEPLOY_COLOUR, deployCardCount } from './session-row-deploy'
import { rowTimers } from './session-row-timer-memory'
import { useWaitClock } from './use-wait-clock'

const COLOURS = {
  red: 'bg-red-500',
  pink: 'bg-pink-500',
  orange: 'bg-orange-500',
  green: 'bg-emerald-500',
  amber: 'bg-amber-500',
  deploy: 'bg-[#a371f7]',
  blue: 'bg-sky-400 dark:bg-sky-500',
  grey: 'bg-zinc-400 dark:bg-zinc-500',
  violet: 'bg-violet-500',
  unknown: 'bg-zinc-400 dark:bg-zinc-500'
} as const

type CardColour = keyof typeof COLOURS

/** One entry per distinct card colour, in urgency order. No backend reads. */
export function sessionCardColours(
  session: SessionInfo,
  executionUnknown: number
): { colour: CardColour; count: number }[] {
  const attention = hasFreshKanbanObservation(session) ? session.kanban_triage_attention : undefined
  const aged = attention?.count ?? 0
  const agedParked = attention?.parked ?? 0
  const agedHeld = attention?.held ?? 0
  const parked = Math.max(0, (session.kanban_parked ?? 0) - agedParked)
  const held = Math.max(0, (session.kanban_held ?? 0) - agedHeld)
  const stalled = Math.max(0, (session.kanban_stalled ?? 0) - (attention?.stalled ?? 0))
  const live = Math.max(0, (session.kanban_active ?? 0) - parked - held - aged)
  const work = sidebarCardWork(session)
  const queued = Math.min(live, work.queued)
  const quiet = Math.min(Math.max(0, live - queued), work.quiet)
  const parkedDeploy = Math.min(Math.max(0, parked - stalled), deployCardCount(session))
  const liveDeploy = Math.min(live - queued - quiet, Math.max(0, deployCardCount(session) - parkedDeploy))

  const counts: Record<CardColour, number> = {
    red: (session.needs_you?.length ?? session.kanban_blocked ?? 0) + aged,
    pink: held,
    orange: stalled + quiet,
    green: queued,
    amber: session.kanban_attention ?? 0,
    deploy: parkedDeploy + liveDeploy,
    blue: live - queued - quiet - liveDeploy,
    grey: Math.max(0, parked - stalled) - parkedDeploy + executionUnknown + Number(Boolean(session.kanban_unknown)),
    violet: session.kanban_unseen ?? 0,
    unknown: 0
  }

  return (Object.keys(COLOURS) as CardColour[]).flatMap(colour =>
    counts[colour] > 0 ? [{ colour, count: counts[colour] }] : []
  )
}

/** Retained work is not completion; expired observations cannot assert its current state. */
function backgroundCardColours(session: SessionInfo): ReturnType<typeof sessionCardColours> {
  const colours = sessionCardColours(session, 0)

  if (hasFreshKanbanObservation(session)) {
    return colours
  }

  const count = colours
    .filter(item => item.colour !== 'amber' && item.colour !== 'violet' && item.colour !== 'red')
    .reduce((sum, item) => sum + item.count, 0)

  return [
    ...colours.filter(item => item.colour === 'red'),
    ...(count > 0 ? [{ colour: 'unknown' as const, count }] : [])
  ]
}

export function aggregateCardColours(sessions: SessionInfo[]): ReturnType<typeof sessionCardColours> {
  const totals = new Map<CardColour, number>()

  for (const session of sessions) {
    for (const { colour, count } of backgroundCardColours(session)) {
      totals.set(colour, (totals.get(colour) ?? 0) + count)
    }
  }

  return (Object.keys(COLOURS) as CardColour[]).flatMap(colour => {
    const count = totals.get(colour) ?? 0

    return count > 0 ? [{ colour, count }] : []
  })
}

export const runningCardCount = (session: SessionInfo): number =>
  sessionCardColours(session, 0).find(item => item.colour === 'blue')?.count ?? 0

const overdueTriageCount = (session: SessionInfo): number =>
  hasFreshKanbanObservation(session) ? (session.kanban_triage_attention?.count ?? 0) : 0

export function BackgroundCardSquares({ sessions }: { sessions: SessionInfo[] }) {
  const tick = useStore($kanbanObservationTick)
  // The input can stay unchanged while freshness expires. Do not hide its retained work.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const colours = useMemo(() => aggregateCardColours(sessions), [sessions, tick])

  return (
    <CardSquares attention={sessions.reduce((sum, s) => sum + overdueTriageCount(s), 0)} colours={colours} counts />
  )
}

const trailingColours = (session: SessionInfo, executionUnknown: number) =>
  sessionCardColours(session, executionUnknown).filter(item => item.colour !== 'blue' && item.colour !== 'grey')

export function SessionRowCardSquares({
  session,
  executionUnknown
}: {
  session: SessionInfo
  executionUnknown: number
}) {
  const counts = useContext(CardCountsContext)
  const colours = counts ? backgroundCardColours(session) : trailingColours(session, executionUnknown)

  return counts ? (
    <BackgroundCardSquares sessions={[session]} />
  ) : (
    <CardSquares attention={overdueTriageCount(session)} colours={colours} />
  )
}

export function CardSquares({
  colours,
  counts = false,
  attention = 0
}: {
  colours: ReturnType<typeof sessionCardColours>
  counts?: boolean
  /** How many of the red cards are overdue triage rather than human asks. */
  attention?: number
}) {
  const { t } = useI18n()

  if (!colours.length) {
    return null
  }

  const label = colours
    .flatMap(({ colour, count }) => {
      if (colour === 'unknown') {
        return [`${t.messaging.unknown} ${count}`]
      }

      // Red also paints overdue triage (agent attention); keep the human asks' own label beside it.
      const aged = colour === 'red' ? Math.min(count, Math.max(0, attention)) : 0

      return [
        ...(count - aged > 0 ? [`${enSessionRowStatus.cardColours[colour]} ${count - aged}`] : []),
        ...(aged > 0 ? [`${enSessionRowStatus.cardColours.amber} ${aged}`] : [])
      ]
    })
    .join(' · ')

  return (
    <Tip label={label} side="top">
      <span
        aria-label={label}
        className={cn(
          'pointer-events-auto ml-1 inline-flex items-center gap-[2px] align-middle',
          counts && 'flex-wrap justify-end'
        )}
        data-testid="session-row-card-squares"
        role="img"
      >
        {colours.map(({ colour, count }) =>
          counts || colour === 'orange' ? (
            <CardCountSquare category={colour} count={count} key={colour} />
          ) : (
            <span
              aria-hidden="true"
              className={`size-[6px] shrink-0 rounded-[1.5px] ${COLOURS[colour]}`}
              data-card-colour={colour}
              key={colour}
            />
          )
        )}
      </span>
    </Tip>
  )
}

/** Keep the gateway marks last, and don't displace a slot-ending opt-in PR chip on empty rows. On a light-blue row
 *  (CI / deploy / timer wait) the ETA readout replaces the squares. */
export function useFlatRowCardMarks(
  session: SessionInfo,
  executionUnknown: number,
  gatewayIcon: ReactNode,
  statusStripe?: null | SessionStatusStripe
): ReactNode {
  return flatRowCardMarks(session, executionUnknown, gatewayIcon, statusStripe, useContext(CardCountsContext))
}

export function flatRowCardMarks(
  session: SessionInfo,
  executionUnknown: number,
  gatewayIcon: ReactNode,
  statusStripe?: null | SessionStatusStripe,
  counts = false
): ReactNode {
  const now = Date.now() / 1000

  const readouts = !counts && statusStripe === 'external'
    ? sessionWaitEtas(session, now).filter(eta => waitReadout(eta, now) !== null)
    : []

  const colours = counts ? backgroundCardColours(session) : trailingColours(session, executionUnknown)

  if (!gatewayIcon && !readouts.length && !colours.length && !rowTimers(session).cards.length) {
    return null
  }

  return (
    <span className="pointer-events-none whitespace-nowrap text-[0.625rem] leading-none text-(--ui-text-tertiary)">
      {counts ? (
        <BackgroundCardSquares sessions={[session]} />
      ) : readouts.length ? (
        <SessionRowCardTimers session={session}>
          {title => <SessionRowEtaReadout etas={readouts} timerTitle={title} />}
        </SessionRowCardTimers>
      ) : (
        <CardSquares colours={colours} />
      )}
      {!readouts.length && <SessionRowCardTimers session={session} />}
      {gatewayIcon}
    </span>
  )
}

/** Only the soonest-ending wait is visible; all wait and elapsed details remain in the tooltip. */
export function SessionRowEtaReadout({ etas, timerTitle = '' }: { etas: WaitEta[]; timerTitle?: string }) {
  const [fast, setFast] = useState(false)
  const now = useWaitClock(fast)

  const readouts = etas
    .map(eta => {
      const readout = waitReadout(eta, now)

      return readout && { ...readout, deploy: eta.wait_kind === 'deploy' }
    })
    .filter(r => r !== null)

  const [lead] = [...readouts].sort(byLeft)

  const nearMinute = lead !== undefined && Math.min(lead.waitedS, Math.abs(lead.leftS ?? Infinity)) < 60

  useEffect(() => {
    setFast(nearMinute)
  }, [nearMinute])

  if (!lead) {
    return null
  }

  const title = [...readouts.map(r => r.title), ...(timerTitle ? [timerTitle] : [])].join('\n')

  return (
    <Tip label={<span className="whitespace-pre-line">{title}</span>} side="top">
      <span
        aria-label={title}
        className="pointer-events-auto ml-1 inline-flex items-baseline text-right align-middle tabular-nums"
        data-over={lead.over ? 'true' : undefined}
        data-testid="session-row-eta"
        role="img"
      >

        <span
          className={lead.unknown ? undefined : cn('font-medium', !lead.over && !lead.deploy && 'text-sky-400')}
          data-eta="left"
          style={lead.over ? { color: ORANGE_OVER } : lead.deploy ? { color: DEPLOY_COLOUR } : undefined}
        >
          {lead.left}
        </span>
      </span>
    </Tip>
  )
}

const byLeft = (a: WaitReadout, b: WaitReadout): number => (a.leftS ?? Infinity) - (b.leftS ?? Infinity)

/** The ETA of every light-blue wait the row carries (CI / deploy / timer cards that are not down). */
export function sessionWaitEtas(session: SessionInfo, now: number): WaitEta[] {
  return (session.kanban_external_cards ?? []).flatMap(card =>
    card.eta && isWaitKind(card.eta.wait_kind) && deriveExternalVisual(card.external, now) !== 'down' ? [card.eta] : []
  )
}
