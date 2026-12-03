import { describe, expect, it } from 'vitest'

import { routeSessionId, sessionRoute } from '../routes'

import { isRouteSessionMismatch, routedSessionHasHistory } from './route-session-state'

describe('isRouteSessionMismatch', () => {
  it('keeps the composer mounted when auto-compression rotates root to tip', () => {
    const sessions = [{ id: 'tip-2', _lineage_root_id: 'root-1' }]

    expect(isRouteSessionMismatch('root-1', 'tip-2', sessions)).toBe(false)
    expect(isRouteSessionMismatch('tip-2', 'root-1', sessions)).toBe(false)
  })

  it('still suppresses the previous chat while a genuinely different route loads', () => {
    const sessions = [{ id: 'selected', _lineage_root_id: null }]

    expect(isRouteSessionMismatch('next-session', 'selected', sessions)).toBe(true)
    expect(isRouteSessionMismatch('next-session', null, sessions)).toBe(true)
  })

  it('does not require a session row when the selected and routed ids already agree', () => {
    expect(isRouteSessionMismatch('same', 'same', [])).toBe(false)
    expect(isRouteSessionMismatch(null, 'same', [])).toBe(false)
    expect(
      isRouteSessionMismatch('worker-empty', 'worker-empty', [], {
        activeRuntimeId: null,
        contextSwitching: false,
        messagesEmpty: true,
        transcriptStoredSessionId: null
      })
    ).toBe(false)
  })

  it('keeps the same-session route visible while a context switch is in flight', () => {
    const sessions = [{ id: 'a', _lineage_root_id: null }]

    expect(
      isRouteSessionMismatch('a', 'a', sessions, {
        activeRuntimeId: 'r',
        contextSwitching: true,
        messagesEmpty: false,
        transcriptStoredSessionId: 'a'
      }),
      'a profile swap while route == selected must not blank the chat to the splash'
    ).toBe(false)
  })

  it('keeps only the routed chat whose active view owns an existing transcript during selection churn', () => {
    const routedSessionId = routeSessionId(sessionRoute('session-a'))

    const sessions = [
      { id: 'session-a', _lineage_root_id: null },
      { id: 'session-b', _lineage_root_id: null }
    ]

    const activeTranscript = {
      activeRuntimeId: 'runtime-a',
      contextSwitching: false,
      messagesEmpty: false,
      transcriptStoredSessionId: 'session-a'
    }

    expect(isRouteSessionMismatch(routedSessionId, null, sessions, activeTranscript)).toBe(false)
    expect(isRouteSessionMismatch(routedSessionId, 'session-b', sessions, activeTranscript)).toBe(false)

    expect(
      isRouteSessionMismatch('session-b', 'session-a', sessions, activeTranscript),
      'genuine navigation must suppress session A'
    ).toBe(true)
    expect(
      isRouteSessionMismatch(routedSessionId, null, sessions, { ...activeTranscript, contextSwitching: true }),
      'profile or connection switches must not retain the prior context'
    ).toBe(true)
    expect(
      isRouteSessionMismatch(routedSessionId, null, sessions, { ...activeTranscript, messagesEmpty: true }),
      'a route with no prior transcript must keep loading'
    ).toBe(true)
    expect(
      isRouteSessionMismatch(routedSessionId, null, sessions, {
        ...activeTranscript,
        activeRuntimeId: 'runtime-b',
        transcriptStoredSessionId: 'session-b'
      }),
      'a background chat must never publish into the routed foreground'
    ).toBe(true)
  })
})

describe('routedSessionHasHistory', () => {
  it('detects whether the routed session has stored messages', () => {
    const sessions = [
      { id: 'empty-row', message_count: 0 },
      { id: 'populated-row', message_count: 2 }
    ] as never

    expect(routedSessionHasHistory(null, sessions)).toBe(false)
    expect(routedSessionHasHistory('empty-row', sessions)).toBe(false)
    expect(routedSessionHasHistory('populated-row', sessions)).toBe(true)
  })
})
