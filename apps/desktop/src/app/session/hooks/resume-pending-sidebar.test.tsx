import type { GatewayEvent } from '@hermes/shared'
import { QueryClient } from '@tanstack/react-query'
import { act, cleanup, render, renderHook, screen } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, describe, expect, it } from 'vitest'

import { SessionStatusDot } from '@/app/chat/session-status-dot'
import { resolveSessionStripe, SessionRowStatusStripe } from '@/app/chat/sidebar/session-row-stripe'
import { enSessionRowStatus } from '@/i18n/en_session_row_status'
import { clearAllPrompts } from '@/store/prompts'
import { setActiveSessionId, setAwaitingResponse, setBusy, setMessages, setSessions } from '@/store/session'
import { $sessionDotStateById, hasLiveTurn, showsRunningArc } from '@/store/session-dot-state'
import { clearAllSessionStates } from '@/store/session-states'
import { makeSessionInfo } from '@/test/session-info'

import { useMessageStream } from './use-message-stream'
import { useSessionStateCache } from './use-session-state-cache'

const RUNTIME = 'recovery-runtime'
const STORED = 'recovery-stored'
const noop = async () => undefined

const row = makeSessionInfo({
  id: STORED,
  unread: true,
  outcome: {
    kind: 'done',
    status: {
      coverage: { reasons: [], state: 'complete' },
      generation: 1,
      identity: { gateway: 'local', owner_epoch: 'e1', profile: 'default', session_id: STORED },
      kind: 'done',
      presentation: { reason_codes: [], stripe: 'done' },
      revision: 1,
      status_version: 1
    }
  }
})

function openStream() {
  setSessions([row])
  setActiveSessionId(RUNTIME)

  const { result } = renderHook(() => {
    const busyRef = useRef(false)
    const queryClient = useRef(new QueryClient()).current

    const cache = useSessionStateCache({
      activeSessionId: RUNTIME,
      selectedStoredSessionId: STORED,
      busyRef,
      setBusy,
      setAwaitingResponse,
      setMessages
    })

    return useMessageStream({
      ...cache,
      queryClient,
      hydrateFromStoredSession: noop,
      refreshHermesConfig: noop,
      refreshSessions: noop
    })
  })

  const send = (type: GatewayEvent['type'], payload: GatewayEvent['payload'] = {}, sessionId = RUNTIME) =>
    act(() => result.current.handleGatewayEvent({ type, session_id: sessionId, payload }))

  send('session.info', { running: false, stored_session_id: STORED })

  return send
}

afterEach(() => {
  cleanup()
  clearAllPrompts()
  clearAllSessionStates()
  setSessions([])
  setActiveSessionId(null)
})

describe('live pending recovery in the sidebar', () => {
  it('overrides stale canonical green with interrupted, non-idle presentation until explicitly cleared', () => {
    const send = openStream()
    expect(resolveSessionStripe(row, true).statusStripe).toBe('done')
    render(<SessionStatusDot session={row} storedSessionId={STORED} />)

    send('session.info', { resume_pending: true, resume_reason: 'persistence_unreachable' })
    expect($sessionDotStateById.get()[STORED]).toBe('interrupted')
    expect(hasLiveTurn('interrupted')).toBe(true)
    expect(showsRunningArc('interrupted')).toBe(false)
    const stripe = resolveSessionStripe(row, true)
    expect(stripe).toEqual({ outcomePainted: false, statusStripe: 'attention' })
    expect(row.outcome?.status?.presentation?.stripe).toBe('done')
    expect(screen.getByRole('status').getAttribute('data-session-status-dot')).toBe('attention')
    expect(screen.getByRole('status').getAttribute('aria-label')).toBe(enSessionRowStatus.outcomeUnresolved('interrupted'))

    const { container } = render(<SessionRowStatusStripe session={row} {...stripe} />)
    expect(container.querySelector('[data-status-stripe="attention"]')?.getAttribute('aria-label'))
      .toBe(enSessionRowStatus.outcomeUnresolved('interrupted'))

    send('session.info', { model: 'unchanged' })
    send('session.info', { resume_pending: false }, 'other-runtime')
    send('session.info', { resume_pending: false }, '')
    expect($sessionDotStateById.get()[STORED]).toBe('interrupted')
    expect(resolveSessionStripe({ ...row, archived: true }, true).statusStripe).toBeNull()

    send('session.info', { resume_pending: false })
    expect($sessionDotStateById.get()[STORED]).not.toBe('interrupted')
    expect(resolveSessionStripe(row, true).statusStripe).toBe('done')
  })

  it('clears recovery on a new message.start without changing stored outcome authority', () => {
    const send = openStream()
    send('session.info', { resume_pending: true, resume_reason: 'persistence_unreachable' })
    expect($sessionDotStateById.get()[STORED]).toBe('interrupted')

    send('message.start', { turn_id: 'resumed-turn' })
    expect($sessionDotStateById.get()[STORED]).toBe('working')
    expect(resolveSessionStripe(row, true).statusStripe).toBe('done')
  })
})
