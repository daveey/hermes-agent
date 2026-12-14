import { useStore } from '@nanostores/react'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { hermesApiAs } from '@/api/client'
import { getLatestSessionMessages } from '@/hermes'
import { chatMessageText } from '@/lib/chat-messages'
import { $gatewayReadyAt } from '@/store/live-sync'
import { $notifications, clearNotifications } from '@/store/notifications'
import {
  $activeSessionId,
  $messages,
  $resumeExhaustedSessionId,
  $resumeFailedSessionId,
  $selectedStoredSessionId,
  setActiveSessionId,
  setAwaitingResponse,
  setBusy,
  setMessages,
  setResumeReattachSessionId,
  setSelectedStoredSessionId
} from '@/store/session'
import { clearAllSessionStates } from '@/store/session-states'

import { ResumeReconnectBanner, useResumeThreadLoading } from '../../chat/resume-reconnect-banner'

import { watchResumeHealth } from './resume-health-recovery'
import { useResumeReattach } from './use-resume-reattach'
import { useSessionActions } from './use-session-actions'
import { $resumeReconnect, isTransientResumeError } from './use-session-actions/resume-latches'
import { useSessionStateCache } from './use-session-state-cache'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getLatestSessionMessages: vi.fn(),
  getSession: vi.fn(),
  listAllProfileSessions: vi.fn(),
  setApiRequestProfile: vi.fn()
}))
vi.mock('@/store/profile', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn().mockResolvedValue(undefined),
  ensureGatewayProfile: vi.fn().mockResolvedValue(undefined)
}))
vi.mock('@/store/gateway', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  requestGatewayForAgent: vi.fn(),
  requestGatewayForProfile: vi.fn(),
  retainGatewayForAgent: vi.fn(async () => () => undefined)
}))

type Resume = ReturnType<typeof useSessionActions>['resumeSession']
vi.mock('@/api/client', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  hermesApiAs: vi.fn().mockRejectedValue(new Error('503'))
}))
const rpc = vi.fn()
let resolveStalledResume: (value: unknown) => void
const messages = [{ role: 'assistant', content: 'Your saved conversation', timestamp: 1 }]

function Harness({ onReady }: { onReady: (resume: Resume) => void }) {
  const activeSessionId = useStore($activeSessionId)
  const selectedStoredSessionId = useStore($selectedStoredSessionId)
  const transcript = useStore($messages)
  const busyRef = useRef(false)
  const creatingSessionRef = useRef(false)

  const cache = useSessionStateCache({
    activeSessionId,
    busyRef,
    selectedStoredSessionId,
    setAwaitingResponse,
    setBusy,
    setMessages
  })

  const actions = useSessionActions({
    ...cache,
    activeSessionId,
    busyRef,
    creatingSessionRef,
    getRouteToken: () => 'outage-test',
    getRoutedStoredSessionId: () => 'stored-1',
    navigate: vi.fn() as never,
    requestGateway: rpc,
    routedSessionId: 'stored-1',
    selectedStoredSessionId
  })

  useResumeReattach({
    ...cache,
    activeSessionId,
    creatingSessionRef,
    currentView: 'chat',
    gatewayState: 'open',
    resumeSession: actions.resumeSession,
    routedSessionId: 'stored-1'
  })
  useEffect(() => onReady(actions.resumeSession), [actions.resumeSession, onReady])

  const loading = useResumeThreadLoading('stored-1', activeSessionId ? undefined : 'session')

  return (
    <>
      {loading && <div data-testid="session-spinner" />}
      <ResumeReconnectBanner onRetryResume={id => void actions.resumeSession(id, true)} sessionId="stored-1" />
      <div data-testid="transcript">{transcript.map(chatMessageText).join('\n')}</div>
    </>
  )
}

async function start(error: Error | null | 'silent-timeout' = new Error('503 storage_unavailable')) {
  vi.useFakeTimers()
  rpc.mockImplementation(async (method: string, _params: unknown, timeoutMs?: number) => {
    if (method === 'session.resume') {
      if (error === 'silent-timeout') {
        return new Promise((_resolve, reject) => {
          setTimeout(() => reject(new Error('session.resume timed out')), timeoutMs)
        })
      }

      if (error === null) {
        return new Promise(resolve => {
          resolveStalledResume = resolve
        })
      }

      throw error
    }

    return {}
  })
  vi.mocked(getLatestSessionMessages).mockRejectedValue(new Error('ECONNREFUSED'))
  let resume!: Resume
  render(
    <Harness
      onReady={ready => {
        resume = ready
      }}
    />
  )
  await act(async () => {
    const pending = resume('stored-1', true)

    if (error !== null && error !== 'silent-timeout') {
      await pending
    }
  })

  return resume
}

function recover() {
  vi.mocked(getLatestSessionMessages).mockResolvedValue({ session_id: 'stored-1', messages } as never)
  rpc.mockImplementation(async (method: string) =>
    method === 'session.resume'
      ? { session_id: 'runtime-1', stored_session_id: 'stored-1', messages, running: false, model: 'test' }
      : {}
  )
}

const resumeCalls = () => rpc.mock.calls.filter(([method]) => method === 'session.resume').length

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  clearNotifications()
  clearAllSessionStates()
  $resumeReconnect.set(null)
  $resumeFailedSessionId.set(null)
  $resumeExhaustedSessionId.set(null)
  setResumeReattachSessionId(null)
  setActiveSessionId(null)
  setSelectedStoredSessionId(null)
  setMessages([])
  vi.clearAllMocks()
})

it('surfaces a silent resume stall, suppresses the spinner, and recovers on the existing flight', async () => {
  await start(null)
  expect(screen.getByTestId('session-spinner')).toBeTruthy()
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  await act(() => vi.advanceTimersByTimeAsync(5999))
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  await act(() => vi.advanceTimersByTimeAsync(1))
  expect(screen.getByRole('button', { name: 'Retry now' }).hasAttribute('disabled')).toBe(false)
  expect(screen.queryByTestId('session-spinner')).toBeNull()
  expect($resumeFailedSessionId.get()).toBeNull()
  expect(rpc.mock.calls.find(([method]) => method === 'session.resume')?.[2]).toBe(6000)
  // A late reply before the backoff fires still owns this attempt.
  await act(async () =>
    resolveStalledResume({
      session_id: 'runtime-1',
      stored_session_id: 'stored-1',
      messages,
      running: false,
      model: 'test'
    })
  )
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
})

it('retries after the scoped RPC deadline releases a silent flight, then recovers', async () => {
  await start('silent-timeout')
  await act(() => vi.advanceTimersByTimeAsync(6000))
  expect(screen.getByTestId('resume-reconnect-banner')).toBeTruthy()
  expect(screen.queryByTestId('session-spinner')).toBeNull()
  expect(resumeCalls()).toBe(1)
  recover()
  await act(() => vi.advanceTimersByTimeAsync(2000))
  expect(resumeCalls()).toBe(2)
  expect($activeSessionId.get()).toBe('runtime-1')
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  await act(() => vi.advanceTimersByTimeAsync(30_000))
  expect(resumeCalls()).toBe(2)
})

it('does not arm a reconnect incident after a fast switch settles', async () => {
  const resume = await start()
  recover()
  await act(() => resume('stored-1', true))
  await act(() => vi.advanceTimersByTimeAsync(30_000))
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  expect(resumeCalls()).toBe(2)
})

it('recovers after RPC and REST both fail twice, keeping the transcript and dismissing the notice', async () => {
  await start()
  expect(screen.getByRole('status').textContent).toBe('Hub / Control Plane temporarily unavailable.')
  expect($resumeFailedSessionId.get()).toBeNull()
  expect($notifications.get()).toEqual([])
  await act(() => vi.advanceTimersByTimeAsync(1000))
  expect(resumeCalls()).toBe(2)
  expect(screen.getByTestId('resume-reconnect-banner').textContent).toContain('Retrying in 2s.')
  // An already visible transcript must survive further failures.
  act(() =>
    setMessages([
      {
        id: 'saved',
        role: 'assistant',
        parts: [{ type: 'text', text: 'Your saved conversation' }],
        createdAt: new Date()
      }
    ] as never)
  )
  await act(() => vi.advanceTimersByTimeAsync(2000))
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  recover()
  await act(() => vi.advanceTimersByTimeAsync(4000))
  expect($activeSessionId.get()).toBe('runtime-1')
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  expect($resumeExhaustedSessionId.get()).toBeNull()
})

it('Retry now skips the countdown and cancels the pending automatic retry', async () => {
  await start(new Error('session.resume timed out'))
  recover()
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Retry now' }))
  })
  expect(resumeCalls()).toBe(2)
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  await act(() => vi.advanceTimersByTimeAsync(30_000))
  expect(resumeCalls()).toBe(2)
})

it.each(['gateway', 'online'])('retries immediately when %s recovers', async signal => {
  await start()
  recover()
  await act(async () => {
    if (signal === 'gateway') {
      $gatewayReadyAt.set(Date.now())
    }

    if (signal === 'online') {
      window.dispatchEvent(new Event('online'))
    }
  })
  expect(resumeCalls()).toBe(2)
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
})

it('recovers through the persisted probe while gateway health alone would report ok', async () => {
  vi.mocked(hermesApiAs).mockImplementation(async (_owner, request) => {
    if (request.path === '/v1/health') {
      return { status: 'ok' }
    }

    throw new Error('503 storage_unavailable')
  })
  await start()

  for (const delay of [1000, 2000, 4000]) {
    await act(() => vi.advanceTimersByTimeAsync(delay))
  }

  recover()
  vi.mocked(hermesApiAs).mockResolvedValue({ status: 'ok' })
  await act(() => vi.advanceTimersByTimeAsync(1000))
  expect($activeSessionId.get()).toBe('runtime-1')
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  vi.mocked(hermesApiAs).mockRejectedValue(new Error('503'))
})

it('allows a slow remote persisted read without overlap or a premature recovery signal', async () => {
  vi.useFakeTimers()
  const recovered = vi.fn()
  const api = vi.mocked(hermesApiAs)
  api.mockImplementation((_owner, request) => new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('timeout')), request.timeoutMs)
    setTimeout(() => {
      clearTimeout(timeout)
      resolve({ messages: [] })
    }, 3000)
  }))
  const stop = watchResumeHealth('remote/session', recovered)

  try {
    await vi.advanceTimersByTimeAsync(2999)
    expect(api).toHaveBeenCalledTimes(1)
    expect(recovered).not.toHaveBeenCalled()
    expect(api.mock.calls[0][1]).toEqual({
      path: '/api/sessions/remote%2Fsession/messages?limit=1&order=latest',
      timeoutMs: 5000
    })
    await vi.advanceTimersByTimeAsync(1001)
    expect(api).toHaveBeenCalledTimes(2)
    expect(recovered).not.toHaveBeenCalled()
    stop()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(api).toHaveBeenCalledTimes(2)
    expect(recovered).not.toHaveBeenCalled()
  } finally {
    stop()
    api.mockRejectedValue(new Error('503'))
  }
})

it('backs off failed persisted probes to 8s and signals recovery only once after a failure', async () => {
  vi.useFakeTimers()
  const api = vi.mocked(hermesApiAs)
  api.mockRejectedValue(new Error('503 storage_unavailable'))
  const recovered = vi.fn()
  const stop = watchResumeHealth('stored-1', recovered)

  try {
    await vi.advanceTimersByTimeAsync(0)

    for (const delay of [1000, 2000, 4000, 8000, 8000]) {
      const before = api.mock.calls.length
      await vi.advanceTimersByTimeAsync(delay - 1)
      expect(api).toHaveBeenCalledTimes(before)
      await vi.advanceTimersByTimeAsync(1)
      expect(api).toHaveBeenCalledTimes(before + 1)
      expect(recovered).not.toHaveBeenCalled()
    }

    api.mockResolvedValue({ messages: [] })
    await vi.advanceTimersByTimeAsync(7999)
    expect(recovered).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(1)
    expect(recovered).toHaveBeenCalledTimes(1)
    const calls = api.mock.calls.length
    await vi.advanceTimersByTimeAsync(30_000)
    expect(api).toHaveBeenCalledTimes(calls)
  } finally {
    stop()
    api.mockRejectedValue(new Error('503'))
  }
})

it('retries when omitted transcript REST remains unavailable', async () => {
  await start()
  rpc.mockImplementation(async () => ({
    session_id: 'runtime-1',
    messages: [],
    messages_omitted: true,
    message_count: 4
  }))

  for (const delay of [1000, 2000, 4000, 8000, 8000]) {
    await act(() => vi.advanceTimersByTimeAsync(delay))
    expect($resumeReconnect.get()).not.toBeNull()
    expect($resumeFailedSessionId.get()).toBeNull()
  }

  recover()
  await act(() => vi.advanceTimersByTimeAsync(8000))
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
})

it('retries transient warm activation preserving the transcript', async () => {
  const resume = await start()
  recover()
  await act(() => vi.advanceTimersByTimeAsync(1000))
  rpc.mockImplementation(async (method: string) => {
    if (method === 'session.activate') {
      throw new Error('storage_unavailable')
    }

    return {}
  })
  await act(() => resume('stored-1', true))
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  expect($resumeReconnect.get()).not.toBeNull()
  const before = rpc.mock.calls.length
  await act(() => vi.advanceTimersByTimeAsync(1000))
  expect(rpc.mock.calls.length).toBeGreaterThan(before)
})

it('continues at the capped exponential delay beyond the permanent retry budget', async () => {
  await start()

  for (const delay of [1000, 2000, 4000, 8000, 8000, 8000]) {
    const before = resumeCalls()
    await act(() => vi.advanceTimersByTimeAsync(delay - 1))
    expect(resumeCalls()).toBe(before)
    await act(() => vi.advanceTimersByTimeAsync(1))
    expect(resumeCalls()).toBe(before + 1)
  }

  expect($resumeExhaustedSessionId.get()).toBeNull()
})

it('keeps retrying warm transcript hydration when activation succeeds but REST fails', async () => {
  const resume = await start()
  recover()
  await act(() => vi.advanceTimersByTimeAsync(1000))
  vi.mocked(getLatestSessionMessages).mockRejectedValue(new Error('503 storage_unavailable'))
  rpc.mockImplementation(async () => ({
    session_id: 'runtime-1',
    session_key: 'stored-1',
    running: false,
    messages: [],
    messages_omitted: true,
    info: {}
  }))
  await act(() => resume('stored-1', true))
  expect(screen.getByTestId('transcript').textContent).toBe('Your saved conversation')
  expect($resumeReconnect.get()).not.toBeNull()
  recover()
  await act(() => vi.advanceTimersByTimeAsync(1000))
  expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
})

it.each(['Could not connect to Hermes gateway', 'socket is not open'])(
  'recovers native transport failure: %s',
  async message => {
    await start(new Error(message))
    expect($resumeReconnect.get()).not.toBeNull()
    expect($notifications.get()).toEqual([])
    recover()
    await act(() => vi.advanceTimersByTimeAsync(1000))
    expect($activeSessionId.get()).toBe('runtime-1')
    expect(screen.queryByTestId('resume-reconnect-banner')).toBeNull()
  }
)

it.each([
  [new Error('session.resume timed out'), true],
  [new Error('storage_unavailable'), true],
  [Object.assign(new Error('unavailable'), { status: 503 }), true],
  [Object.assign(new Error('connect'), { code: 'ECONNREFUSED' }), true],
  [new Error('session not found'), false],
  [Object.assign(new Error('Unauthorized'), { status: 401 }), false],
  [Object.assign(new Error('Kanban worker transcript'), { code: 4132 }), false],
  [new Error('permission denied'), false]
])('classifies %s without turning permanent refusals into outages', (error, expected) => {
  expect(isTransientResumeError(error)).toBe(expected)
})
