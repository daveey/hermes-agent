import { act, cleanup, render, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  setSessionMutedRemote: vi.fn()
}))

vi.mock('@/store/notifications', () => ({ notifyError: vi.fn() }))

import { PaneTab } from '@/components/ui/pane-tab'
import { setSessionMutedRemote } from '@/hermes'
import {
  type CommittedStripeReport,
  resetCommittedStripeReports,
  setCommittedStripeReporter
} from '@/store/committed-stripe-report'
import { setSessions } from '@/store/session'
import {
  $blockedSessionIds,
  $muteWriteGuard,
  MUTE_WRITE_GUARD_MS,
  rememberParkRow,
  resetParkRowsForTests,
  toggleSessionBlocked
} from '@/store/session-blocked'
import { resetStripeTransitionLog } from '@/store/session-dot-state'
import { canonicalOutcome } from '@/test/canonical-outcome'
import type { SessionInfo } from '@/types/hermes'
import type { SessionOutcome } from '@/types/session-outcome'

import { SessionStatusDot } from './session-status-dot'
import { SessionTabAccent } from './session-tab-accent'
import { SessionRowStatusStripe, useSessionRowStripe } from './sidebar/session-row-stripe'

const reports: CommittedStripeReport[] = []

const makeRow = (outcome: SessionOutcome, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({
    id: 'chat-1',
    profile: 'default',
    connection_id: 'hermes-hub',
    message_count: 4,
    muted: outcome.status?.kind === 'muted',
    outcome,
    started_at: 0,
    title: 'chat-1',
    ...extra
  }) as SessionInfo

const latestReport = (surface: CommittedStripeReport['surface']) =>
  reports.filter(report => report.surface === surface).at(-1)

function mountSurfaces(initialSession: SessionInfo) {
  setSessions([initialSession])

  const rowHook = renderHook(({ session }) => useSessionRowStripe(session, 'idle', true), {
    initialProps: { session: initialSession }
  })

  const stripeView = render(
    <SessionRowStatusStripe
      outcomePainted={rowHook.result.current.outcomePainted}
      session={initialSession}
      statusStripe={rowHook.result.current.statusStripe}
    />
  )

  const dotView = render(<SessionStatusDot session={initialSession} storedSessionId={initialSession.id} />)

  const tabView = render(
    <SessionTabAccent session={initialSession} storedSessionId={initialSession.id}>
      <PaneTab active>Chat</PaneTab>
    </SessionTabAccent>
  )

  const syncStripe = (session: SessionInfo) => {
    stripeView.rerender(
      <SessionRowStatusStripe
        outcomePainted={rowHook.result.current.outcomePainted}
        session={session}
        statusStripe={rowHook.result.current.statusStripe}
      />
    )
  }

  return {
    rerender(nextSession: SessionInfo) {
      setSessions([nextSession])
      rowHook.rerender({ session: nextSession })
      syncStripe(nextSession)
      dotView.rerender(<SessionStatusDot session={nextSession} storedSessionId={nextSession.id} />)
      tabView.rerender(
        <SessionTabAccent session={nextSession} storedSessionId={nextSession.id}>
          <PaneTab active>Chat</PaneTab>
        </SessionTabAccent>
      )
    },
    syncStripe,
    rowStripe: () => rowHook.result.current.statusStripe,
    outcomePainted: () => rowHook.result.current.outcomePainted,
    stripeEl: () => stripeView.container.querySelector('[data-slot="session-status-stripe"]'),
    dotEl: () => dotView.container.querySelector('[data-session-status-dot]'),
    tabEl: () => tabView.container.querySelector('[data-session-tab-accent]')
  }
}

beforeEach(() => {
  reports.length = 0
  resetCommittedStripeReports()
  setCommittedStripeReporter(async (_row, report) => {
    reports.push(report)

    return { ok: true }
  })
  $blockedSessionIds.set([])
  $muteWriteGuard.set(new Map())
  resetParkRowsForTests()
  resetStripeTransitionLog()
  setSessions([])
  vi.mocked(setSessionMutedRemote).mockReset()
})

afterEach(() => {
  cleanup()
  setCommittedStripeReporter(null)
  resetCommittedStripeReports()
  $blockedSessionIds.set([])
  $muteWriteGuard.set(new Map())
  resetParkRowsForTests()
  setSessions([])
  vi.useRealTimers()
})

describe('optimistic ⌘B park/unpark paint', () => {
  it('paints a done (green) row stripe and dot grey in the same tick while POST is pending, and rolls back on failure', async () => {
    const doneOutcome = canonicalOutcome('done', { revision: 10 }, { kind: 'done', summary: 'All done' })
    const session = makeRow(doneOutcome, { muted: false })
    const ui = mountSurfaces(session)

    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')
    expect(ui.dotEl()?.className).toContain('bg-(--ui-success)')
    expect(latestReport('row')).not.toHaveProperty('local_override')
    expect(latestReport('dot')).not.toHaveProperty('local_override')

    let rejectPost!: (err: Error) => void
    vi.mocked(setSessionMutedRemote).mockImplementation(
      () => new Promise((_resolve, reject) => (rejectPost = reject))
    )

    // Same tick: POST is still pending, yet stripe + dot immediately paint grey (`blocked`).
    act(() => {
      expect(toggleSessionBlocked(session.id)).toBe(true)
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.outcomePainted()).toBe(false)
    expect(ui.stripeEl()?.getAttribute('data-status-stripe')).toBe('blocked')
    expect(ui.stripeEl()?.className).toContain('--color-zinc-400')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')
    expect(ui.dotEl()?.className).toContain('--color-zinc-400')
    expect(ui.tabEl()?.getAttribute('data-session-tab-accent')).toBe('blocked')

    expect(latestReport('row')).toMatchObject({ local_override: 'park', revision: 10, stripe: 'blocked' })
    expect(latestReport('dot')).toMatchObject({ local_override: 'park', revision: 10, stripe: 'blocked' })
    expect(latestReport('tab')).toMatchObject({ local_override: 'park', revision: 10, stripe: 'blocked' })

    // A stale poll refresh arriving while POST is still pending preserves the optimistic grey paint.
    act(() => {
      ui.rerender(makeRow(doneOutcome, { muted: false, title: 'chat-1 refreshed' }))
    })
    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')

    // Backend POST fails -> clean rollback restores the prior green paint and clears local_override.
    await act(async () => {
      rejectPost(new Error('503 hub slow'))
      await Promise.resolve()
      await Promise.resolve()
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('done')
    expect(ui.outcomePainted()).toBe(true)
    expect(ui.stripeEl()?.getAttribute('data-status-stripe')).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')
    expect(ui.dotEl()?.className).toContain('bg-(--ui-success)')
    expect(latestReport('row')).toMatchObject({ revision: 10, stripe: 'done' })
    expect(latestReport('row')).not.toHaveProperty('local_override')
    expect(latestReport('dot')).toMatchObject({ revision: 10, stripe: 'done' })
    expect(latestReport('dot')).not.toHaveProperty('local_override')
  })

  it('paints unpark of a muted row non-grey in the same tick, keeps it across stale refreshes, and rolls back on failure', async () => {
    const mutedOutcome = canonicalOutcome(
      'blocked',
      { kind: 'muted', revision: 12, presentation: { stripe: 'blocked', reason_codes: ['muted'] } },
      { kind: 'muted' }
    )

    const session = makeRow(mutedOutcome, { muted: true })
    const ui = mountSurfaces(session)

    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')

    let rejectPost!: (err: Error) => void
    vi.mocked(setSessionMutedRemote).mockImplementation(
      () => new Promise((_resolve, reject) => (rejectPost = reject))
    )

    // Unpark while POST is pending -> immediately non-grey (`none` / null because no pre-mute stripe was known).
    act(() => {
      expect(toggleSessionBlocked(session.id)).toBe(false)
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBeNull()
    expect(ui.stripeEl()).toBeNull()
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('none')
    expect(ui.dotEl()?.className).toContain('border-(--ui-text-quaternary)')
    expect(ui.dotEl()?.className).not.toContain('bg-(--session-status-color)')
    expect(latestReport('row')).toMatchObject({ local_override: 'park', revision: 12, stripe: 'none' })
    expect(latestReport('dot')).toMatchObject({ local_override: 'park', revision: 12, stripe: 'none' })

    // Failed POST restores the prior grey muted paint.
    await act(async () => {
      rejectPost(new Error('timeout'))
      await Promise.resolve()
      await Promise.resolve()
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')
    expect(latestReport('row')).not.toHaveProperty('local_override')
    expect(latestReport('dot')).not.toHaveProperty('local_override')
  })

  it('restores the remembered pre-mute stripe when unparking a row before canonical clears muted, and holds across slow outcome refresh', async () => {
    vi.useFakeTimers()
    const doneOutcome = canonicalOutcome('done', { revision: 20 }, { kind: 'done' })

    const mutedOutcome = canonicalOutcome(
      'blocked',
      { kind: 'muted', revision: 21, presentation: { stripe: 'blocked', reason_codes: ['muted'] } },
      { kind: 'muted' }
    )

    const session = makeRow(doneOutcome, { muted: false })
    const ui = mountSurfaces(session)

    // 1. Park the done row; backend acks and pushes canonical muted.
    vi.mocked(setSessionMutedRemote).mockResolvedValueOnce({ ok: true, muted: true })
    await act(async () => {
      toggleSessionBlocked(session.id)
      await Promise.resolve()
      await Promise.resolve()
    })
    act(() => {
      ui.rerender(makeRow(mutedOutcome, { muted: true }))
    })
    expect(ui.rowStripe()).toBe('blocked')
    expect(latestReport('row')).not.toHaveProperty('local_override')

    // 2. Unpark: POST acks, but backend hasn't pushed new outcome yet (even past MUTE_WRITE_GUARD_MS).
    vi.mocked(setSessionMutedRemote).mockResolvedValueOnce({ ok: true, muted: false })
    await act(async () => {
      expect(toggleSessionBlocked(session.id)).toBe(false)
      await Promise.resolve()
      await Promise.resolve()
    })
    ui.syncStripe(makeRow(mutedOutcome, { muted: false }))

    // Immediately paints pre-mute stripe (`done`, green) with `local_override: 'park'`.
    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')
    expect(ui.dotEl()?.className).toContain('bg-(--ui-success)')
    expect(latestReport('row')).toMatchObject({ local_override: 'park', revision: 21, stripe: 'done' })
    expect(latestReport('dot')).toMatchObject({ local_override: 'park', revision: 21, stripe: 'done' })

    // Even after 15s (past MUTE_WRITE_GUARD_MS) when a poll arrives with muted=false but stale muted outcome,
    // optimistic unpark stays painted until canonical outcome updates.
    act(() => {
      vi.advanceTimersByTime(MUTE_WRITE_GUARD_MS + 5_000)
      const stalePoll = makeRow(mutedOutcome, { muted: false })
      rememberParkRow(stalePoll)
      ui.rerender(stalePoll)
    })
    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')

    // Once backend finally pushes non-muted canonical outcome, local_override clears.
    const nextOutcome = canonicalOutcome('waiting', { revision: 22 }, { kind: 'waiting' })
    act(() => {
      ui.rerender(makeRow(nextOutcome, { muted: false }))
    })
    expect(ui.rowStripe()).toBe('waiting')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('waiting')
    expect(latestReport('row')).toMatchObject({ revision: 22, stripe: 'waiting' })
    expect(latestReport('row')).not.toHaveProperty('local_override')
  })

  it('control: a live own turn keeps running precedence, and a mid-turn park shows its pending state on the dot', () => {
    const runningOutcome = canonicalOutcome(
      'waiting',
      { kind: 'running', revision: 30, presentation: { stripe: 'waiting', reason_codes: ['own_turn_active'] } },
      { kind: 'running' }
    )

    const session = makeRow(runningOutcome, { muted: false })
    const ui = mountSurfaces(session)

    // Without a write: paints canonical running, no pending park.
    expect(ui.rowStripe()).toBe('waiting')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('waiting')
    expect(ui.dotEl()?.getAttribute('aria-label')).toBe('Running')
    expect(ui.dotEl()?.className).toContain('bg-(--ui-accent)')
    expect(ui.dotEl()?.getAttribute('data-park-pending')).toBeNull()

    // Press ⌘B mid-turn (POST pending): live own turn STILL beats park on stripe & status,
    // while dot shows the pending park indicator (dimmed/outlined grey).
    vi.mocked(setSessionMutedRemote).mockImplementation(() => new Promise(() => undefined))
    act(() => {
      expect(toggleSessionBlocked(session.id)).toBe(true)
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('waiting')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('waiting')
    expect(ui.dotEl()?.getAttribute('aria-label')).toBe('Running')
    expect(ui.dotEl()?.getAttribute('data-park-pending')).toBe('true')
    expect(ui.dotEl()?.className).toContain('border-(--color-zinc-400)')

    // When the turn finishes and backend publishes done while the park write is still active,
    // it immediately paints grey (`blocked`).
    const doneOutcome = canonicalOutcome('done', { revision: 31 }, { kind: 'done' })
    act(() => {
      ui.rerender(makeRow(doneOutcome, { muted: false }))
    })
    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-park-pending')).toBeNull()
    expect(latestReport('row')).toMatchObject({ local_override: 'park', revision: 31, stripe: 'blocked' })
  })
})
