import { useStore } from '@nanostores/react'
import { useMemo } from 'react'

import { CardCountSquare } from '@/components/ui/card-count-squares'
import { Tip } from '@/components/ui/tooltip'
import type { SessionInfo } from '@/hermes'
import { enSessionRowStatus } from '@/i18n/en_session_row_status'
import { cn } from '@/lib/utils'
import { $kanbanObservationTick } from '@/store/kanban-observation'
import {
  $cardNoCardsFilter,
  $cardStatusFilter,
  $sidebarSessionsPreCardFilter,
  CARD_FILTER_CATEGORIES,
  type CardFilterCategory,
  clearCardStatusFilters,
  sessionHasOpenCards,
  toggleCardNoCardsFilter,
  toggleCardStatusFilter
} from '@/store/session-filter'

import { sessionCardColours } from './session-row-card-squares'

const COLOUR_WORDS: Record<CardFilterCategory, string> = {
  amber: 'Yellow',
  blue: 'Blue',
  deploy: 'Purple',
  green: 'Green',
  grey: 'Grey',
  orange: 'Orange',
  pink: 'Pink',
  red: 'Red',
  violet: 'Violet'
}

const plural = (n: number, word: string) => `${n} ${n === 1 ? word : `${word}s`}`

export function sessionMatchesCardFilter(
  session: SessionInfo,
  picked: readonly CardFilterCategory[],
  noCards: boolean
): boolean {
  if (picked.length === 0 && !noCards) {
    return true
  }

  if (noCards && !sessionHasOpenCards(session)) {
    return true
  }

  if (picked.length === 0) {
    return false
  }

  const present = new Set(sessionCardColours(session, 0).map(item => item.colour))

  return picked.some(key => present.has(key))
}

export function aggregateCardFilterCounts(sessions: readonly SessionInfo[]): {
  noCardsCount: number
  totals: Record<CardFilterCategory, number>
} {
  const totals: Record<CardFilterCategory, number> = {
    amber: 0,
    blue: 0,
    deploy: 0,
    green: 0,
    grey: 0,
    orange: 0,
    pink: 0,
    red: 0,
    violet: 0
  }

  let noCardsCount = 0

  for (const session of sessions) {
    for (const { colour, count } of sessionCardColours(session, 0)) {
      if (colour in totals) {
        totals[colour as CardFilterCategory] += count
      }
    }

    if (!sessionHasOpenCards(session)) {
      noCardsCount++
    }
  }

  return { noCardsCount, totals }
}

/** [daveey] Card-status filter boxes at the right end of the Sessions zone's
 *  tab strip (beside Sessions / Bots). Reads Desktop's own `sessionCardColours`
 *  directly so the counts and colours stay in lockstep with sidebar rows. */
export function SessionStatusFilterStrip({ minimized, panes }: { minimized?: boolean; panes: readonly string[] }) {
  const sessions = useStore($sidebarSessionsPreCardFilter)
  const picked = useStore($cardStatusFilter)
  const noCards = useStore($cardNoCardsFilter)
  const tick = useStore($kanbanObservationTick)
  const anySelected = picked.length > 0 || noCards

  // eslint-disable-next-line react-hooks/exhaustive-deps
  const { noCardsCount, totals } = useMemo(() => aggregateCardFilterCounts(sessions), [sessions, tick])

  if (minimized || !panes.includes('sessions') || (sessions.length === 0 && !anySelected)) {
    return null
  }

  const items = CARD_FILTER_CATEGORIES.filter(key => totals[key] > 0 || picked.includes(key))

  return (
    <div
      className="flex min-w-0 max-w-[65%] shrink items-center overflow-x-auto overflow-y-hidden [-webkit-app-region:no-drag] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      data-sessions-tab-strip=""
      onPointerDown={event => event.stopPropagation()}
    >
      <span
        aria-label="Card categories"
        className="inline-flex items-center gap-[2px] whitespace-nowrap px-1 text-xs"
        data-slot="session-status-filters"
        role="group"
      >
        <Tip label="All: clear every card category filter" side="bottom">
          <button
            aria-label="All: clear every card category filter"
            aria-pressed={!anySelected}
            className={cn(
              'inline-flex h-5 cursor-pointer items-center rounded-full border border-transparent px-1 text-[11px] text-(--ui-text-secondary)',
              !anySelected && 'border-(--ui-text-tertiary) bg-(--ui-stroke-secondary)'
            )}
            data-selected={anySelected ? '0' : '1'}
            data-status-all="1"
            onClick={event => {
              event.stopPropagation()
              clearCardStatusFilters()
            }}
            type="button"
          >
            all
          </button>
        </Tip>
        {items.map(key => {
          const on = picked.includes(key)
          const count = totals[key]
          const label = enSessionRowStatus.cardColours[key]
          const tip = `${COLOUR_WORDS[key]}: ${label}, ${plural(count, 'card')}. Click to ${on ? 'deselect' : 'select'}`

          return (
            <Tip key={key} label={tip} side="bottom">
              <button
                aria-label={tip}
                aria-pressed={on}
                className={cn(
                  'inline-flex h-5 cursor-pointer items-center rounded-full border border-transparent px-1',
                  on && 'border-(--ui-text-tertiary) bg-(--ui-stroke-secondary)',
                  anySelected && !on && 'opacity-45'
                )}
                data-dimmed={anySelected && !on ? '1' : '0'}
                data-selected={on ? '1' : '0'}
                data-status={key}
                onClick={event => {
                  event.stopPropagation()
                  toggleCardStatusFilter(key)
                }}
                type="button"
              >
                <CardCountSquare category={key} count={count} />
              </button>
            </Tip>
          )
        })}
        <Tip
          label={`Dashed: sessions with no open cards, ${plural(noCardsCount, 'session')} in your list. Click to ${noCards ? 'deselect' : 'select'}`}
          side="bottom"
        >
          <button
            aria-label={`Dashed: sessions with no open cards, ${plural(noCardsCount, 'session')} in your list. Click to ${noCards ? 'deselect' : 'select'}`}
            aria-pressed={noCards}
            className={cn(
              'inline-flex h-5 cursor-pointer items-center rounded-full border border-transparent px-1',
              noCards && 'border-(--ui-text-tertiary) bg-(--ui-stroke-secondary)',
              anySelected && !noCards && 'opacity-45'
            )}
            data-dimmed={anySelected && !noCards ? '1' : '0'}
            data-selected={noCards ? '1' : '0'}
            data-status="nocards"
            onClick={event => {
              event.stopPropagation()
              toggleCardNoCardsFilter()
            }}
            type="button"
          >
            <CardCountSquare category="dashed" count={noCardsCount} />
          </button>
        </Tip>
      </span>
    </div>
  )
}
