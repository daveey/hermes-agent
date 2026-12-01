import { act, cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/hermes'
import { I18nProvider } from '@/i18n'
import { mergeOfflineFallback } from '@/store/offline-sessions'

import { flatRowCardMarks, runningCardCount, sessionCardColours } from './session-row-card-squares'
import { compactElapsed } from './session-row-card-timers'

const NOW = 1_800_000_000

it.each([undefined, 'ci', 'clock'] as const)(
  'omits non-deploy waiting cards (%s) from elapsed timers so only running/blocked/deploy show',
  waitKind => {
    vi.useFakeTimers({ now: NOW * 1000 })

    const { container } = draw(
      {
        kanban_observed_at: NOW,
        kanban_timed_cards: [
          {
            id: 'wait',
            title: 'External wait',
            state: 'waiting',
            since: NOW - 720,
            ...(waitKind ? { wait_kind: waitKind } : {})
          }
        ],
        kanban_external_cards: waitKind
          ? [
              {
                task_id: 'wait',
                external: { service: 'CI', health: 'ok', job: 'running' },
                eta: { wait_kind: waitKind, waited_since: NOW - 720, expected_s: 1800 }
              }
            ]
          : undefined
      },
      waitKind ? 'external' : null
    )

    expect(container.querySelector('[data-card-timer]')).toBeNull()
    expect(container.querySelector('[data-testid="session-row-card-timers"]')).toBeNull()

    if (waitKind) {
      expect(container.querySelector('[data-testid="session-row-eta"]')).not.toBeNull()
    } else {
      expect(
        flatRowCardMarks(
          {
            kanban_observed_at: NOW,
            kanban_timed_cards: [{ id: 'wait', title: 'External wait', state: 'waiting', since: NOW - 720 }]
          } as SessionInfo,
          0,
          null
        )
      ).toBeNull()
    }
  }
)

it('keeps running, blocked, and deploy timers while dropping ci/clock waits on a mixed row', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const { container, getByTestId } = draw(
    {
      kanban_observed_at: NOW,
      kanban_timed_cards: [
        { id: 'run', title: 'Active worker', state: 'running', since: NOW - 120 },
        { id: 'ci', title: 'PR checks', state: 'waiting', wait_kind: 'ci', since: NOW - 180 },
        { id: 'clock', title: 'Wake timer', state: 'waiting', wait_kind: 'clock', since: NOW - 240 },
        { id: 'deploy', title: 'Hub deploy', state: 'waiting', wait_kind: 'deploy', since: NOW - 300 },
        { id: 'ask', title: 'Needs input', state: 'blocked', since: NOW - 360 }
      ],
      kanban_external_cards: [
        {
          task_id: 'clock',
          external: { service: 'timer', adapter: 'clock', health: 'ok', job: 'unknown' },
          eta: { wait_kind: 'clock', waited_since: NOW - 240, expected_s: 3600 }
        }
      ]
    },
    'external'
  )

  expect(getByTestId('session-row-eta')).not.toBeNull()
  expect(container.querySelectorAll('[data-card-timer]')).toHaveLength(0)
  const title = getByTestId('session-row-eta').getAttribute('aria-label')
  expect(title).toContain('Active worker · Running · 2m')
  expect(title).toContain('Hub deploy · Waiting on deploy · 5m')
  expect(title).toContain('Needs input · Needs you · 6m')
})

it('refuses a future deploy wait clock even with a fresh observation', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const { container } = draw({
    kanban_observed_at: NOW,
    kanban_timed_cards: [{ id: 'owner', title: 'Future deploy', state: 'waiting', wait_kind: 'deploy', since: NOW + 1 }]
  })

  expect(container.querySelector('[data-card-timer]')).toBeNull()
})

it.each([
  { kanban_observed_at: NOW - 901 },
  { kanban_observed_at: undefined },
  { kanban_observed_at: NOW + 1 },
  { kanban_observed_at: NOW, offline_cached: true }
])('never shows an unverified deploy-wait clock: %j', fields => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const { container } = draw({
    ...fields,
    kanban_timed_cards: [
      { id: 'owner', title: 'Waiting on deploy', state: 'waiting', wait_kind: 'deploy', since: NOW - 720 }
    ]
  })

  expect(container.querySelector('[data-card-timer]')).toBeNull()
})

const timer = (id: string, state: 'running' | 'blocked', age: number) => ({
  id,
  title: `Card ${id}`,
  state,
  since: NOW - age
})

const draw = (fields: Partial<SessionInfo>, stripe: Parameters<typeof flatRowCardMarks>[3] = null) =>
  render(
    <I18nProvider configClient={null} initialLocale="en">
      <div data-sidebar-session-id="s">
        {flatRowCardMarks(fields as SessionInfo, 0, <i data-testid="cloud" />, stripe)}
      </div>
    </I18nProvider>
  )

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('removes grey squares but preserves counts and the running-card count', () => {
  const fields = { kanban_active: 3, kanban_parked: 1 }
  const { container } = draw(fields)
  expect(container.querySelector('[data-card-colour="grey"]')).toBeNull()
  expect(sessionCardColours(fields as SessionInfo, 0)).toContainEqual({ colour: 'grey', count: 1 })
  expect(runningCardCount(fields as SessionInfo)).toBe(2)
})

it('shows only the oldest blocked clock, overflow, full tooltip, and cloud last', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const cards = [
    timer('b', 'blocked', 70),
    timer('a', 'running', 45),
    timer('c', 'running', 50),
    timer('d', 'running', 40),
    timer('e', 'blocked', 65),
    timer('f', 'blocked', 60)
  ]

  const { container, getByTestId } = draw({ kanban_timed_cards: cards, kanban_timed_more: 2 })
  const timers = getByTestId('session-row-card-timers')
  expect(
    [...timers.querySelectorAll('[data-card-timer]')].map(c => [c.getAttribute('data-card-timer'), c.textContent])
  ).toEqual([['blocked', '1m']])
  expect(container.querySelector('[data-card-timer="blocked"]')?.className).toContain('text-red-500')
  expect(container.querySelector('[data-timer-overflow]')?.textContent).toBe('…')

  for (const c of cards) {
    expect(timers.getAttribute('aria-label')).toContain(c.title)
  }

  expect(timers.getAttribute('aria-label')).toContain('Running · 45s')
  expect(timers.getAttribute('aria-label')).toContain('Needs you · 1m')
  expect(timers.getAttribute('aria-label')).toContain('… +2')
  expect(timers.nextElementSibling).toBe(getByTestId('cloud'))
  expect(getByTestId('cloud').nextElementSibling).toBeNull()
})

it('suppresses stale clocks on owner-list failure and restores them after an authoritative list', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const live = {
    id: 's',
    profile: 'default',
    connection_id: 'local',
    kanban_observed_at: NOW,
    kanban_timed_cards: [timer('a', 'running', 45), timer('b', 'blocked', 70)],
    kanban_timed_more: 2
  } as SessionInfo

  const [offline] = mergeOfflineFallback([live], [], { ['local\u0000default']: false })
  expect(offline.offline_cached).toBe(true)
  const first = draw(offline)
  expect(first.container.querySelector('[data-card-timer]')).toBeNull()
  expect(first.container.querySelector('[data-timer-overflow]')).toBeNull()
  first.unmount()
  const [recovered] = mergeOfflineFallback([live], [offline], { ['local\u0000default']: true })
  const { container } = draw(recovered)
  expect(container.querySelector('[data-card-timer="running"]')).toBeNull()
  expect(container.querySelector('[data-card-timer="blocked"]')?.textContent).toBe('1m')
})

it('without blockers leads with the oldest running or deploy clock', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const first = draw({
    kanban_observed_at: NOW,
    kanban_timed_cards: [
      timer('new', 'running', 60),
      { id: 'deploy', title: 'Deploy', state: 'waiting', wait_kind: 'deploy', since: NOW - 180 },
      timer('old', 'running', 120)
    ]
  })

  expect(first.container.querySelectorAll('[data-card-timer]')).toHaveLength(1)
  expect(first.container.querySelector('[data-card-timer]')?.textContent).toBe('3m')
  expect(first.container.querySelector('[data-timer-overflow]')).not.toBeNull()
  first.unmount()
  const single = draw({ kanban_timed_cards: [timer('only', 'running', 60)] })
  expect(single.container.querySelector('[data-card-timer]')?.textContent).toBe('1m')
  expect(single.container.querySelector('[data-timer-overflow]')).toBeNull()
})

it('does not start a display clock on rows without timed cards', () => {
  vi.useFakeTimers({ now: NOW * 1000 })
  const before = vi.getTimerCount()
  draw({})
  expect(vi.getTimerCount()).toBe(before)
})

it('ticks locally across seconds/minutes without any backend read', () => {
  vi.useFakeTimers({ now: NOW * 1000 })
  const fetch = vi.fn()
  vi.stubGlobal('fetch', fetch)
  const { container } = draw({ kanban_timed_cards: [timer('a', 'running', 59)] })
  expect(container.querySelector('[data-card-timer]')?.textContent).toBe('59s')
  act(() => vi.advanceTimersByTime(1000))
  expect(container.querySelector('[data-card-timer]')?.textContent).toBe('1m')
  expect(fetch).not.toHaveBeenCalled()
})

it('shrinks its timer budget on a narrow row without dropping tooltip details', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  let resize: ResizeObserverCallback = () => {}
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(callback: ResizeObserverCallback) {
        resize = callback
      }
      observe() {}
      disconnect() {}
    }
  )
  const cards = Array.from({ length: 6 }, (_, i) => timer(`${i}`, 'running', 3900))
  const { container, getByTestId } = draw({ kanban_timed_cards: cards })
  act(() => resize([{ contentRect: { width: 120 } } as ResizeObserverEntry], {} as ResizeObserver))
  expect(container.querySelectorAll('[data-card-timer]').length).toBe(1)
  expect(container.querySelector('[data-timer-overflow]')).not.toBeNull()

  for (const c of cards) {
    expect(getByTestId('session-row-card-timers').getAttribute('aria-label')).toContain(c.title)
  }
})

it('keeps ETA and other coloured marks alongside elapsed clocks with the cloud last', () => {
  vi.useFakeTimers({ now: NOW * 1000 })

  const fields: Partial<SessionInfo> = {
    kanban_timed_cards: [timer('a', 'running', 45)],
    kanban_held: 1,
    kanban_attention: 1,
    kanban_stalled: 1,
    kanban_unseen: 1,
    kanban_external_cards: [
      {
        task_id: 'ci',
        external: { service: 'CI', health: 'ok', job: 'running' },
        eta: { wait_kind: 'clock', waited_since: NOW - 60, expected_s: 120 }
      }
    ]
  }

  const first = draw(fields)

  for (const colour of ['pink', 'amber', 'orange', 'violet']) {
    expect(first.container.querySelector(`[data-card-colour="${colour}"]`)).not.toBeNull()
  }

  const stuck = first.container.querySelector('[data-card-colour="orange"]')
  expect(stuck?.textContent).toBe('1')
  expect(stuck?.className).toContain('border-orange-500')
  expect(first.container.querySelector('[data-card-colour="green"]')).toBeNull()

  first.unmount()
  const { getByTestId, queryByTestId } = draw(fields, 'external')
  expect(queryByTestId('session-row-card-timers')).toBeNull()
  expect(getByTestId('session-row-eta').nextElementSibling).toBe(getByTestId('cloud'))
  expect(getByTestId('session-row-eta').getAttribute('aria-label')).toContain('Card a · Running · 45s')
})

it.each([
  [45, '45s'],
  [780, '13m'],
  [3900, '1h5m'],
  [172800, '2d'],
  [-1, '0s']
])('formats %s compactly', (s, text) => {
  expect(compactElapsed(Number(s))).toBe(text)
})
