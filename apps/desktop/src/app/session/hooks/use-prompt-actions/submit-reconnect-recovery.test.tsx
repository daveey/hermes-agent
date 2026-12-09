import { JsonRpcGatewayError } from '@hermes/shared'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $gateway } from '@/store/gateway'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $messages, setGatewayState, setMessages } from '@/store/session'

import { actRender, Harness, type HarnessHandle, RUNTIME_SESSION_ID } from './index-test-utils'
import { clearStoredJournal } from './prepared-submissions-test-utils'
import { clearSingleFlightSessionResumeState } from './single-flight-resume'
import { isGatewayDisconnectError } from './utils'

vi.mock('@/hermes', () => ({
  getLatestSessionMessages: vi.fn(async () => ({ messages: [], session_id: 'session' })),
  getProfiles: vi.fn(async () => ({ profiles: [] })),
  getSession: vi.fn(),
  PROMPT_SUBMIT_REQUEST_TIMEOUT_MS: 1_800_000,
  setApiRequestProfile: vi.fn(),
  transcribeAudio: vi.fn()
}))

vi.mock('@/store/gateway', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  requestGatewayForAgent: vi.fn()
}))

describe('usePromptActions mid-submit gateway disconnect recovery', () => {
  const STORED_SESSION_ID = 'local-craftmax-reconnect-test'
  const RECOVERED_SESSION_ID = 'rt-reconnected-789'

  beforeEach(() => {
    clearSingleFlightSessionResumeState()
    clearStoredJournal()
    clearNotifications()
    setMessages([])
    window.localStorage.removeItem('hermes.desktop.composerQueue.v1')
  })

  afterEach(() => {
    cleanup()
    $gateway.set(null)
    setGatewayState('closed')
    vi.restoreAllMocks()
  })

  it('classifies only transient gateway disconnect errors as reconnect-recoverable', () => {
    expect(isGatewayDisconnectError(new Error('Hermes gateway connection closed'))).toBe(true)
    expect(isGatewayDisconnectError(new Error('Hermes gateway is not connected'))).toBe(true)
    expect(isGatewayDisconnectError(new Error('Backend for "hermes-hub" is reconnecting; retry after it settles.'))).toBe(true)
    expect(isGatewayDisconnectError(new JsonRpcGatewayError('Hermes gateway connection closed', { code: 4001 }))).toBe(false)
    expect(isGatewayDisconnectError(new DOMException('Hermes gateway connection closed', 'AbortError'))).toBe(false)
    expect(isGatewayDisconnectError(new Error('Provider rate limited'))).toBe(false)
  })

  it('waits for reconnect and reconciles an already-completed turn with the same submission_id without showing Prompt failed', async () => {
    const fakeGateway = { connectionState: 'closed' as 'closed' | 'open' }
    $gateway.set(fakeGateway as never)
    setGatewayState('connecting')

    const seenSubmissionIds: string[] = []
    let submitCalls = 0
    const refreshSessions = vi.fn(async () => undefined)

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method === 'prompt.submit') {
        submitCalls += 1
        seenSubmissionIds.push(String(params?.submission_id ?? ''))

        if (submitCalls === 1) {
          throw new Error('Hermes gateway connection closed')
        }

        // Backend already finished the turn while the SSH tunnel was stalled.
        return {
          session_id: String(params?.session_id ?? RUNTIME_SESSION_ID),
          status: 'terminal',
          submission_id: String(params?.submission_id ?? '')
        } as never
      }

      return {} as never
    })

    let handle: HarnessHandle | null = null
    await actRender(
      <Harness
        onReady={h => (handle = h)}
        refreshSessions={refreshSessions}
        requestGateway={requestGateway}
        storedSessionId={STORED_SESSION_ID}
      />
    )

    const submitPromise = handle!.submitText('yes do that')

    // Simulate the gateway reconnecting shortly after the force-close.
    await new Promise(resolve => setTimeout(resolve, 25))
    fakeGateway.connectionState = 'open'
    setGatewayState('open')

    const ok = await submitPromise

    expect(ok).toBe(true)
    expect(submitCalls).toBe(2)
    expect(seenSubmissionIds[0]).toBeTruthy()
    expect(seenSubmissionIds[1]).toBe(seenSubmissionIds[0])
    expect(refreshSessions).toHaveBeenCalled()
    expect($notifications.get().filter(n => n.kind === 'error')).toHaveLength(0)
    expect($messages.get().some(m => Boolean(m.error))).toBe(false)
  })

  it('resumes the stored session after reconnect if the runtime id expired while disconnected', async () => {
    const fakeGateway = { connectionState: 'closed' as 'closed' | 'open' }
    $gateway.set(fakeGateway as never)
    setGatewayState('connecting')

    const calls: Array<{ method: string; submissionId?: string; sessionId?: string }> = []
    let submitCalls = 0

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      calls.push({
        method,
        sessionId: typeof params?.session_id === 'string' ? params.session_id : undefined,
        submissionId: typeof params?.submission_id === 'string' ? params.submission_id : undefined
      })

      if (method === 'prompt.submit') {
        submitCalls += 1

        if (submitCalls === 1) {
          throw new Error('Hermes gateway connection closed')
        }

        if (submitCalls === 2) {
          throw new JsonRpcGatewayError('session not found', { code: 4001 })
        }

        return {
          session_id: RECOVERED_SESSION_ID,
          status: 'started',
          submission_id: String(params?.submission_id ?? '')
        } as never
      }

      if (method === 'session.resume') {
        return { session_id: RECOVERED_SESSION_ID } as never
      }

      return {} as never
    })

    let handle: HarnessHandle | null = null
    await actRender(
      <Harness
        onReady={h => (handle = h)}
        refreshSessions={async () => undefined}
        requestGateway={requestGateway}
        storedSessionId={STORED_SESSION_ID}
      />
    )

    const submitPromise = handle!.submitText('yes do that')

    await new Promise(resolve => setTimeout(resolve, 25))
    fakeGateway.connectionState = 'open'
    setGatewayState('open')

    const ok = await submitPromise

    expect(ok).toBe(true)
    expect(calls.map(c => c.method)).toEqual(['prompt.submit', 'prompt.submit', 'session.resume', 'prompt.submit'])
    expect(calls[0]?.submissionId).toBeTruthy()
    expect(calls[1]?.submissionId).toBe(calls[0]?.submissionId)
    expect(calls[3]?.submissionId).toBe(calls[0]?.submissionId)
    expect(calls[3]?.sessionId).toBe(RECOVERED_SESSION_ID)
    expect($notifications.get().filter(n => n.kind === 'error')).toHaveLength(0)
  })
})
