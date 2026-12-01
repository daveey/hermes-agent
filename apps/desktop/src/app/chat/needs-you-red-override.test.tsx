import { act, cleanup, render, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { PaneTab } from '@/components/ui/pane-tab'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $clarifyRequests } from '@/store/clarify'
import {
  type CommittedStripeReport,
  resetCommittedStripeReports,
  setCommittedStripeReporter
} from '@/store/committed-stripe-report'
import { setSessions } from '@/store/session'
import { $blockedSessionIds, $muteWriteGuard, resetParkRowsForTests } from '@/store/session-blocked'
import { resetStripeTransitionLog } from '@/store/session-dot-state'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'
import { canonicalOutcome } from '@/test/canonical-outcome'
import type { SessionInfo } from '@/types/hermes'
import type { SessionOutcome } from '@/types/session-outcome'

import { SessionStatusDot } from './session-status-dot'
import { SessionTabAccent } from './session-tab-accent'
import { SessionRowStatusStripe, useSessionRowStripe } from './sidebar/session-row-stripe'

const reports: CommittedStripeReport[] = []

const doneOutcome = canonicalOutcome(
  'done',
  { kind: 'done', revision: 42, presentation: { stripe: 'done', reason_codes: ['work_settled'] } },
  { kind: 'done', summary: 'Work settled' }
)

const makeRow = (outcome: SessionOutcome = doneOutcome, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({
    id: '20261130_005748_84cb50',
    profile: 'default',
    connection_id: 'hermes-hub',
    message_count: 6,
    muted: outcome.status?.kind === 'muted',
    outcome,
    started_at: 0,
    title: 'Diagnose cards not getting scheduled',
    ...extra
  }) as SessionInfo

const latestReport = (surface: CommittedStripeReport['surface']) =>
  reports.filter(report => report.surface === surface).at(-1)

function mountSurfaces(session: SessionInfo) {
  setSessions([session])

  const rowHook = renderHook(({ s }) => useSessionRowStripe(s, 'idle', true), {
    initialProps: { s: session }
  })

  const stripeView = render(
    <SessionRowStatusStripe
      outcomePainted={rowHook.result.current.outcomePainted}
      session={session}
      statusStripe={rowHook.result.current.statusStripe}
    />
  )

  const dotView = render(<SessionStatusDot session={session} storedSessionId={session.id} />)

  const tabView = render(
    <SessionTabAccent session={session} storedSessionId={session.id}>
      <PaneTab active>Chat</PaneTab>
    </SessionTabAccent>
  )

  const syncStripe = (s: SessionInfo = session) => {
    stripeView.rerender(
      <SessionRowStatusStripe
        outcomePainted={rowHook.result.current.outcomePainted}
        session={s}
        statusStripe={rowHook.result.current.statusStripe}
      />
    )
  }

  return {
    syncStripe,
    rowStripe: () => rowHook.result.current.statusStripe,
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
  $clarifyRequests.set({})
  clearAllSessionStates()
  resetParkRowsForTests()
  resetStripeTransitionLog()
  setSessions([])
})

afterEach(() => {
  cleanup()
  setCommittedStripeReporter(null)
  resetCommittedStripeReports()
  $clarifyRequests.set({})
  clearAllSessionStates()
  setSessions([])
  window.dispatchEvent(
    new CustomEvent('hermes:session-panel-needs-you', {
      detail: {
        connectionId: 'hermes-hub',
        count: 0,
        profile: 'default',
        questions: [],
        session: '20261130_005748_84cb50'
      }
    })
  )
})

describe('green-vs-red NEEDS YOU session override', () => {
  it('paints RED (stuck) instead of GREEN (done) when Session Panel reports an open NEEDS YOU ask', () => {
    const session = makeRow(doneOutcome)
    const ui = mountSurfaces(session)

    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')

    act(() => {
      window.dispatchEvent(
        new CustomEvent('hermes:session-panel-needs-you', {
          detail: {
            connectionId: 'hermes-hub',
            count: 1,
            profile: 'default',
            questions: ['NEEDS YOUR DECISION: Panel fix PR #4901'],
            session: session.id
          }
        })
      )
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('stuck')
    expect(ui.stripeEl()?.getAttribute('data-status-stripe')).toBe('stuck')
    expect(ui.stripeEl()?.className).toContain('--color-red-500')
    expect(ui.stripeEl()?.getAttribute('aria-label')).toContain('NEEDS YOUR DECISION: Panel fix PR #4901')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('stuck')
    expect(ui.dotEl()?.className).toContain('--color-red-500')
    expect(ui.tabEl()?.getAttribute('data-session-tab-accent')).toBe('stuck')
    expect(latestReport('row')).toMatchObject({ local_override: 'needs_you', revision: 42, stripe: 'stuck' })
    expect(latestReport('dot')).toMatchObject({ local_override: 'needs_you', revision: 42, stripe: 'stuck' })

    // Once answered and Session Panel reports count=0, it cleanly restores canonical done.
    act(() => {
      window.dispatchEvent(
        new CustomEvent('hermes:session-panel-needs-you', {
          detail: {
            connectionId: 'hermes-hub',
            count: 0,
            profile: 'default',
            questions: [],
            session: session.id
          }
        })
      )
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')
    expect(latestReport('row')).not.toHaveProperty('local_override')
  })

  it('paints RED (stuck) instead of GREEN (done) when session.needs_you is non-empty', () => {
    const session = makeRow(doneOutcome, {
      needs_you: [{ kind: 'decision', question: 'Approve PR #4901 merge?', ref: 'req-4901' }]
    })

    const ui = mountSurfaces(session)

    expect(ui.rowStripe()).toBe('stuck')
    expect(ui.stripeEl()?.className).toContain('--color-red-500')
    expect(ui.stripeEl()?.getAttribute('aria-label')).toContain('Approve PR #4901 merge?')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('stuck')
    expect(ui.dotEl()?.className).toContain('--color-red-500')
    expect(ui.tabEl()?.getAttribute('data-session-tab-accent')).toBe('stuck')
    expect(latestReport('row')).toMatchObject({ local_override: 'needs_you', stripe: 'stuck' })
  })

  it('paints RED (stuck) instead of GREEN (done) when an open clarify request exists for the session', () => {
    const session = makeRow(doneOutcome)
    const ui = mountSurfaces(session)

    act(() => {
      publishSessionState('rt-clarify', {
        ...createClientSessionState(session.id),
        needsInput: true,
        storedSessionId: session.id
      })
      $clarifyRequests.set({
        'rt-clarify': {
          questions: [{ choices: ['Yes', 'No'], multiSelect: false, qid: 'q1', question: 'Ship PR #4901?' }],
          requestId: 'clarify-1',
          sessionId: 'rt-clarify'
        }
      })
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('stuck')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('stuck')
    expect(ui.dotEl()?.className).toContain('--color-red-500')
    expect(ui.stripeEl()?.getAttribute('aria-label')).toContain('Ship PR #4901?')

    act(() => {
      $clarifyRequests.set({})
    })
    ui.syncStripe(session)

    expect(ui.rowStripe()).toBe('done')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('done')
  })

  it('control: explicit muted/parked session stays grey even with needs_you', () => {
    const mutedOutcome = canonicalOutcome(
      'blocked',
      { kind: 'muted', revision: 50, presentation: { stripe: 'blocked', reason_codes: ['muted'] } },
      { kind: 'muted' }
    )

    const session = makeRow(mutedOutcome, {
      muted: true,
      needs_you: [{ kind: 'decision', question: 'Hold?', ref: 'req-hold' }]
    })

    const ui = mountSurfaces(session)

    expect(ui.rowStripe()).toBe('blocked')
    expect(ui.dotEl()?.getAttribute('data-session-status-dot')).toBe('blocked')
  })
})
