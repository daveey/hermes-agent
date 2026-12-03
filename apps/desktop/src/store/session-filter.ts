import { atom } from 'nanostores'

import type { SessionInfo } from '@/hermes'
import { Codecs, persistentAtom } from '@/lib/persisted'

export const CARD_FILTER_CATEGORIES = [
  'red',
  'pink',
  'orange',
  'green',
  'amber',
  'deploy',
  'blue',
  'grey',
  'violet'
] as const

export type CardFilterCategory = (typeof CARD_FILTER_CATEGORIES)[number]

const VALID_CARD_FILTER_CATEGORIES = new Set<string>(CARD_FILTER_CATEGORIES)

const cardFilterCategoriesCodec = {
  decode: (raw: string): readonly CardFilterCategory[] => {
    try {
      const parsed = JSON.parse(raw) as unknown

      if (!Array.isArray(parsed)) {
        return []
      }

      return parsed.filter((item): item is CardFilterCategory => typeof item === 'string' && VALID_CARD_FILTER_CATEGORIES.has(item))
    } catch {
      return []
    }
  },
  encode: (value: readonly CardFilterCategory[]): string => JSON.stringify(value)
}

/** Selected card-status categories in the Sessions tab strip (multi-select). */
export const $cardStatusFilter = persistentAtom<readonly CardFilterCategory[]>(
  'hermes.desktop.cardStatusFilter',
  [],
  cardFilterCategoriesCodec
)

/** Whether sessions with no open kanban cards are selected in the Sessions tab strip. */
export const $cardNoCardsFilter = persistentAtom<boolean>('hermes.desktop.cardNoCardsFilter', false, Codecs.bool)

export function toggleCardStatusFilter(category: CardFilterCategory): void {
  const prev = $cardStatusFilter.get()

  $cardStatusFilter.set(prev.includes(category) ? prev.filter(k => k !== category) : [...prev, category])
}

export function toggleCardNoCardsFilter(): void {
  $cardNoCardsFilter.set(!$cardNoCardsFilter.get())
}

export function clearCardStatusFilters(): void {
  $cardStatusFilter.set([])
  $cardNoCardsFilter.set(false)
}

/** Whether the session has any open kanban card: the fields the row's card
 *  squares read (session-row-card-squares.tsx). */
export function sessionHasOpenCards(session: SessionInfo): boolean {
  return (
    (session.kanban_active ?? 0) > 0 ||
    (session.kanban_blocked ?? 0) > 0 ||
    (session.kanban_held ?? 0) > 0 ||
    (session.kanban_parked ?? 0) > 0 ||
    (session.kanban_stalled ?? 0) > 0 ||
    (session.needs_you?.length ?? 0) > 0
  )
}

/** The sidebar's session list with core & gateway filters applied, BEFORE the
 *  card-status tab-strip filter. Published by ChatSidebar while mounted and
 *  read by SessionStatusFilterStrip. */
export const $sidebarSessionsPreCardFilter = atom<readonly SessionInfo[]>([])

export { $renderedSidebarSessions } from './sidebar-rendered-sessions'
