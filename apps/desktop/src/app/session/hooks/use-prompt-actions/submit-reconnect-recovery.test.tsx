import { JsonRpcGatewayError } from '@hermes/shared'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TRANSLATIONS } from '@/i18n'
import { createClientSessionState } from '@/lib/chat-runtime'
import { errorCardActions } from '@/lib/error-surface'
import { errorCardText } from '@/lib/error-surface-copy'
import { $gateway, activeGatewayRoute } from '@/store/gateway'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $connection, setGatewayState, setMessages } from '@/store/session'
import { sessionRpcNeedsProfileRoute } from '@/store/session-request-router'
import { $sessionStates } from '@/store/session-states'

import { actRender, Harness, type HarnessHandle, RUNTIME_SESSION_ID } from './index-test-utils'
import { clearStoredJournal } from './prepared-submissions-test-utils'
import { clearSingleFlightSessionResumeState } from './single-flight-resume'
import { isGatewayDisconnectError, PROMPT_SUBMIT_RECONNECT_WAIT_MS, withGatewayReconnectSubmit } from './utils'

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
  activeGatewayRoute: vi.fn(() => ({ connectionId: 'hermes-hub', profile: 'default' })),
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
    vi.useRealTimers()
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
    expect(handle!.state().messages.some(m => Boolean(m.error))).toBe(false)
  })


  it('shows delivery uncertainty rather than a failed reply after the 25s reconnect wait', async () => {
    vi.useFakeTimers()
    $gateway.set({ connectionState: 'closed' } as never)
    setGatewayState('connecting')

    const requestGateway = vi.fn(async () => {
      throw new Error('Hermes gateway connection closed')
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
    const submit = handle!.submitText('yes do that')
    await vi.advanceTimersByTimeAsync(PROMPT_SUBMIT_RECONNECT_WAIT_MS - 1)
    expect(handle!.state().messages.some(m => Boolean(m.error))).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    expect(await submit).toBe(false)
    expect(requestGateway).toHaveBeenCalledTimes(1)
    const surface = handle!.state().messages.find(m => m.error)?.errorSurface
    expect(surface).toEqual({ code: 'gateway_disconnected', layer: 'gateway', retryable: false })
    const copy = errorCardText(TRANSLATIONS.en.assistant.thread, surface)
    expect(copy.title).toBe('Connection dropped while waiting for the reply')
    expect(copy.body).toContain('may still have been delivered')
    expect(copy.body).toContain('check this thread before retrying')
    expect(errorCardActions(surface)).toEqual({ primary: null })
    expect($notifications.get().filter(n => n.kind === 'error')).toMatchObject([
      { title: copy.title, message: copy.body }
    ])
  })

  it('does not claim uncertain delivery when attachment staging disconnected before prompt.submit', async () => {
    const previousConnection = $connection.get()
    $connection.set({ mode: 'remote' } as never)
    vi.stubGlobal('hermesDesktop', { readFileDataUrl: vi.fn(async () => 'data:text/plain;base64,aGVsbG8=') })

    const requestGateway = vi.fn(async () => {
      throw new Error('Hermes gateway connection closed')
    })

    try {
      let handle: HarnessHandle | null = null
      await actRender(
        <Harness onReady={h => (handle = h)} refreshSessions={async () => undefined} requestGateway={requestGateway} />
      )
      expect(await handle!.submitText('read this', {
        attachments: [{ id: 'file:report.txt', kind: 'file', label: 'report.txt', path: '/client/report.txt', refText: '@file:/client/report.txt' }]
      })).toBe(false)
      expect(requestGateway.mock.calls).toEqual([
        ['file.attach', expect.any(Object)]
      ])
      expect(handle!.state().messages.find(m => m.error)?.errorSurface).toBeUndefined()
      expect($notifications.get().filter(n => n.kind === 'error')).not.toContainEqual(
        expect.objectContaining({ title: 'Connection dropped while waiting for the reply' })
      )
    } finally {
      $connection.set(previousConnection)
      vi.unstubAllGlobals()
    }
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

describe('usePromptActions stale runtime id with no selected stored session', () => {
  const STORED_SESSION_ID = 'local-rollover-stored'
  const RECOVERED_SESSION_ID = 'rt-after-rollover'

  beforeEach(() => {
    clearSingleFlightSessionResumeState()
    clearStoredJournal()
    clearNotifications()
    setMessages([])
    window.localStorage.removeItem('hermes.desktop.composerQueue.v1')
  })

  afterEach(() => {
    cleanup()
    $sessionStates.set({})
    vi.restoreAllMocks()
  })

  // Always-on rollover (:9148 -> :9149): the renderer still holds the old runtime id while the selected
  // stored id ref is unpublished. The runtime's cached state still names its durable session, so the
  // 4001 must resume THAT session instead of surfacing a generic reply-failed card.
  it('resumes the stored session named by the runtime state when no stored target is selected', async () => {
    $sessionStates.set({
      [RUNTIME_SESSION_ID]: { ...createClientSessionState(STORED_SESSION_ID), storedSessionId: STORED_SESSION_ID }
    })

    const calls: Array<{ method: string; sessionId?: string }> = []

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      calls.push({ method, sessionId: typeof params?.session_id === 'string' ? params.session_id : undefined })

      if (method === 'prompt.submit') {
        if (params?.session_id === RUNTIME_SESSION_ID) {
          throw new JsonRpcGatewayError('session not found', { code: 4001 })
        }

        return { session_id: RECOVERED_SESSION_ID, status: 'started', submission_id: String(params?.submission_id ?? '') } as never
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
        selectedStoredSessionIdRef={{ current: null }}
      />
    )

    const ok = await handle!.submitText('keep going')

    expect(ok).toBe(true)
    expect(calls.map(c => c.method)).toEqual(['prompt.submit', 'session.resume', 'prompt.submit'])
    expect(calls[1]).toMatchObject({ sessionId: STORED_SESSION_ID })
    expect(calls[2]?.sessionId).toBe(RECOVERED_SESSION_ID)
    expect($notifications.get().filter(n => n.kind === 'error')).toHaveLength(0)
  })
})

describe('withGatewayReconnectSubmit owner and legacy guards', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    $gateway.set({ connectionState: 'closed' } as never)
    setGatewayState('connecting')
  })

  afterEach(() => {
    $gateway.set(null)
    setGatewayState('closed')
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('waits for a registry-backed foreground owner and reuses the submission_id', async () => {
    const owner = { connectionId: 'hermes-hub', profile: 'default' }
    expect(activeGatewayRoute()).toEqual(owner)
    // Explicit ownership still needs routing; that must not suppress reconnect recovery.
    expect(sessionRpcNeedsProfileRoute(owner)).toBe(true)
    const request = vi.fn().mockRejectedValueOnce(new Error('Hermes gateway connection closed')).mockResolvedValue({ status: 'terminal' })
    const params = { session_id: RUNTIME_SESSION_ID, submission_id: 'reconnect-owner-submission' }
    const attempt = () => request('prompt.submit', params)
    const onUncertain = vi.fn()
    const onReconnectedResult = vi.fn()

    const result = withGatewayReconnectSubmit(attempt, {
      isLegacyAttempted: () => false,
      onReconnectedResult,
      onUncertain,
      owner,
      sessionId: RUNTIME_SESSION_ID
    })

    await vi.advanceTimersByTimeAsync(1_000)
    expect(onUncertain).toHaveBeenCalledOnce()
    expect(request).toHaveBeenCalledTimes(1)
    expect(onReconnectedResult).not.toHaveBeenCalled()
    $gateway.set({ connectionState: 'open' } as never)
    setGatewayState('open')
    await expect(result).resolves.toEqual({ status: 'terminal' })
    expect(request.mock.calls).toEqual([['prompt.submit', params], ['prompt.submit', params]])
    expect(onReconnectedResult).toHaveBeenCalledWith({ status: 'terminal' })
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not wait on foreground reconnect for a non-active secondary owner', async () => {
    const disconnect = new Error('Hermes gateway connection closed')
    const attempt = vi.fn().mockRejectedValue(disconnect)
    const onUncertain = vi.fn()

    const result = withGatewayReconnectSubmit(attempt, {
      isLegacyAttempted: () => false,
      onUncertain,
      owner: { connectionId: 'mac-mini', profile: 'default' },
      sessionId: RUNTIME_SESSION_ID
    })

    // No clock advancement or foreground reconnect is needed to settle this send.
    await expect(result).rejects.toBe(disconnect)
    expect(attempt).toHaveBeenCalledOnce()
    expect(onUncertain).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not wait or replay when the attempt switched to legacy before disconnecting', async () => {
    let legacyAttempted = false
    const disconnect = new Error('Hermes gateway connection closed')

    const attempt = vi.fn(async () => {
      await Promise.resolve()
      legacyAttempted = true
      throw disconnect
    })

    const onUncertain = vi.fn()

    const result = withGatewayReconnectSubmit(attempt, {
      isLegacyAttempted: () => legacyAttempted,
      onUncertain,
      owner: { connectionId: 'hermes-hub', profile: 'default' },
      sessionId: RUNTIME_SESSION_ID
    })

    expect(legacyAttempted).toBe(false)
    await expect(result).rejects.toBe(disconnect)
    expect(legacyAttempted).toBe(true)
    expect(attempt).toHaveBeenCalledOnce()
    expect(onUncertain).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })
})

