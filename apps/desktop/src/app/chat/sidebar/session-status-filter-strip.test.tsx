import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import {
  aggregateCardFilterCounts,
  sessionMatchesCardFilter,
  SessionStatusFilterStrip
} from '@/app/chat/sidebar/session-status-filter-strip'
import type { SessionInfo } from '@/hermes'
import { $sidebarFiltersActive, resetSidebarView } from '@/store/layout'
import {
  $cardNoCardsFilter,
  $cardStatusFilter,
  $sidebarSessionsPreCardFilter,
  clearCardStatusFilters
} from '@/store/session-filter'

function makeSession(overrides: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    ended_at: null,
    input_tokens: 0,
    is_active: true,
    last_active: 1_700_000_000,
    message_count: 2,
    model: 'gpt-5',
    output_tokens: 0,
    preview: null,
    profile: 'default',
    source: 'cli',
    started_at: 1_700_000_000,
    title: overrides.id,
    tool_call_count: 0,
    ...overrides
  }
}

afterEach(() => {
  cleanup()
  $sidebarSessionsPreCardFilter.set([])
  clearCardStatusFilters()
})

describe('SessionStatusFilterStrip', () => {
  it('aggregates counts using sessionCardColours and matches multi-select + no-cards filters', () => {
    const s1 = makeSession({ id: 's1', kanban_active: 2, kanban_blocked: 1 })
    const s2 = makeSession({ id: 's2', kanban_active: 1, kanban_parked: 1 })
    const s3 = makeSession({ id: 's3' })
    const s4 = makeSession({ id: 's4' })

    const { noCardsCount, totals } = aggregateCardFilterCounts([s1, s2, s3, s4])

    expect(totals.red).toBe(1)
    expect(totals.blue).toBe(2)
    expect(totals.grey).toBe(1)
    expect(noCardsCount).toBe(2)

    expect(sessionMatchesCardFilter(s3, [], false)).toBe(true)
    expect(sessionMatchesCardFilter(s1, ['red'], false)).toBe(true)
    expect(sessionMatchesCardFilter(s2, ['red'], false)).toBe(false)
    expect(sessionMatchesCardFilter(s2, ['red', 'grey'], false)).toBe(true)
    expect(sessionMatchesCardFilter(s3, [], true)).toBe(true)
    expect(sessionMatchesCardFilter(s1, [], true)).toBe(false)
    expect(sessionMatchesCardFilter(s1, ['red'], true)).toBe(true)
    expect(sessionMatchesCardFilter(s3, ['red'], true)).toBe(true)
    expect(sessionMatchesCardFilter(s2, ['red'], true)).toBe(false)
  })

  it('renders filter boxes beside Sessions, updates $sidebarFiltersActive, and clears via all or resetSidebarFilters', () => {
    const sessions = [
      makeSession({ id: 's1', kanban_active: 1, kanban_blocked: 1 }),
      makeSession({ id: 's2', kanban_active: 1, kanban_parked: 1 }),
      makeSession({ id: 's3' })
    ]

    $sidebarSessionsPreCardFilter.set(sessions)

    const { container } = render(<SessionStatusFilterStrip panes={['sessions', 'bots']} />)

    const allBtn = container.querySelector('[data-status-all="1"]') as HTMLButtonElement
    const redBtn = container.querySelector('[data-status="red"]') as HTMLButtonElement
    const blueBtn = container.querySelector('[data-status="blue"]') as HTMLButtonElement
    const greyBtn = container.querySelector('[data-status="grey"]') as HTMLButtonElement
    const noCardsBtn = container.querySelector('[data-status="nocards"]') as HTMLButtonElement

    expect(allBtn.getAttribute('aria-pressed')).toBe('true')
    expect(redBtn).not.toBeNull()
    expect(blueBtn).not.toBeNull()
    expect(greyBtn).not.toBeNull()
    expect(noCardsBtn).not.toBeNull()
    expect($sidebarFiltersActive.get()).toBe(false)

    // Select red
    fireEvent.click(redBtn)
    expect($cardStatusFilter.get()).toEqual(['red'])
    expect($sidebarFiltersActive.get()).toBe(true)
    expect(redBtn.getAttribute('aria-pressed')).toBe('true')
    expect(blueBtn.getAttribute('data-dimmed')).toBe('1')

    // Multi-select grey + nocards
    fireEvent.click(greyBtn)
    fireEvent.click(noCardsBtn)
    expect($cardStatusFilter.get()).toEqual(['red', 'grey'])
    expect($cardNoCardsFilter.get()).toBe(true)

    // Clear via resetSidebarView
    resetSidebarView()
    expect($cardStatusFilter.get()).toEqual([])
    expect($cardNoCardsFilter.get()).toBe(false)
    expect($sidebarFiltersActive.get()).toBe(false)

    // Select red again, then click [all]
    fireEvent.click(redBtn)
    expect($cardStatusFilter.get()).toEqual(['red'])
    fireEvent.click(allBtn)
    expect($cardStatusFilter.get()).toEqual([])
    expect(allBtn.getAttribute('aria-pressed')).toBe('true')
  })

  it('hides when minimized, when sessions pane is absent, or when session list is empty with no filter active', () => {
    $sidebarSessionsPreCardFilter.set([makeSession({ id: 's1', kanban_active: 1 })])
    expect(render(<SessionStatusFilterStrip minimized panes={['sessions']} />).container.firstChild).toBeNull()
    cleanup()
    expect(render(<SessionStatusFilterStrip panes={['bots']} />).container.firstChild).toBeNull()
    cleanup()

    $sidebarSessionsPreCardFilter.set([])
    expect(render(<SessionStatusFilterStrip panes={['sessions']} />).container.firstChild).toBeNull()
  })

  it('uses explicit kanban_running and kanban_queued directly without needing execution_observations', () => {
    const s1 = makeSession({ id: 's1', kanban_active: 10, kanban_parked: 4, kanban_queued: 2, kanban_running: 1 })
    const s2 = makeSession({ id: 's2', kanban_active: 5, kanban_parked: 2, kanban_queued: 3, kanban_running: 0 })

    const { totals } = aggregateCardFilterCounts([s1, s2])

    expect(totals.blue).toBe(1)
    expect(totals.green).toBe(5)
    expect(totals.grey).toBe(6)
  })
})
