import { JsonRpcGatewayError } from '@hermes/shared'
import { act, cleanup, render } from '@testing-library/react'
import { useEffect, useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getLatestSessionMessages, getSession, type SessionInfo, type SessionMessage } from '@/hermes'
import { chatMessageText } from '@/lib/chat-messages'
import { createClientSessionState } from '@/lib/chat-runtime'
import * as gateways from '@/store/gateway'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $activeGatewayProfile } from '@/store/profile'
import {
  $readOnlyStoredTranscripts,
  hasReadOnlyStoredTranscript,
  isStoredTranscriptReadOnly,
  KANBAN_WORKER_RESUME_REFUSED_CODE
} from '@/store/read-only-transcript'
import {
  $activeSessionId,
  $messages,
  $resumeExhaustedSessionId,
  $resumeFailedSessionId,
  $resumeReattachSessionId,
  $selectedStoredSessionId,
  _resetSessionOwnerHintsForTests,
  setConnection,
  setSessions
} from '@/store/session'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'

import type { ClientSessionState } from '../../../types'

import { useSessionActions } from './index'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getLatestSessionMessages: vi.fn(),
  getSession: vi.fn()
}))

vi.mock('@/store/profile', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn().mockResolvedValue(undefined),
  ensureGatewayProfile: vi.fn().mockResolvedValue(undefined)
}))

type Resume = ReturnType<typeof useSessionActions>['resumeSession']

function workerRow(id: string, messageCount: number): SessionInfo {
  return {
    ended_at: null,
    id,
    input_tokens: 0,
    is_active: false,
    last_active: 1,
    message_count: messageCount,
    model: null,
    output_tokens: 0,
    preview: null,
    profile: 'default',
    source: 'kanban',
    started_at: 1,
    title: 'Kanban worker run',
    tool_call_count: 0
  }
}

function Harness({
  onReady,
  requestGateway
}: {
  onReady: (resume: Resume) => void
  requestGateway: <T>(method: string, params?: Record<string, unknown>) => Promise<T>
}) {
  const states = useRef(new Map<string, ClientSessionState>())
  const activeSessionIdRef = useRef<string | null>(null)
  const busyRef = useRef(false)
  const creatingSessionRef = useRef(false)
  const runtimeIdByStoredSessionIdRef = useRef(new Map<string, string>())
  const selectedStoredSessionIdRef = useRef<string | null>(null)

  const actions = useSessionActions({
    activeSessionId: null,
    activeSessionIdRef,
    busyRef,
    creatingSessionRef,
    ensureSessionState: () => createClientSessionState(null),
    getRouteToken: () => 'token',
    getRoutedStoredSessionId: () => null,
    navigate: vi.fn() as never,
    requestGateway,
    resetViewSync: vi.fn(),
    routedSessionId: null,
    runtimeIdByStoredSessionIdRef,
    selectedStoredSessionId: null,
    selectedStoredSessionIdRef,
    sessionStateByRuntimeIdRef: states,
    syncSessionStateToView: vi.fn(),
    updateSessionState: (id, updater, storedId) => {
      const next = updater(states.current.get(id) ?? createClientSessionState(storedId ?? null))
      states.current.set(id, next)
      publishSessionState(id, next)

      return next
    }
  })

  useEffect(() => onReady(actions.resumeSession), [actions.resumeSession, onReady])

  return null
}

describe('Kanban worker resume refusal (JSON-RPC 4132) in useSessionActions', () => {
  beforeEach(() => {
    clearAllSessionStates()
    clearNotifications()
    _resetSessionOwnerHintsForTests()
    $readOnlyStoredTranscripts.set(new Set())
    $activeGatewayProfile.set('default')
    $activeSessionId.set(null)
    $selectedStoredSessionId.set(null)
    $messages.set([])
    $resumeFailedSessionId.set(null)
    $resumeReattachSessionId.set(null)
    $resumeExhaustedSessionId.set(null)
    gateways.configureGatewayRegistry({ onEvent: vi.fn(), onActiveRouteChanged: p => $activeGatewayProfile.set(p) })
    setConnection({ connectionId: 'local', mode: 'local' } as never)
    setSessions([])
  })

  afterEach(() => {
    cleanup()
    gateways.closeSecondaryGateways()
    gateways.setPrimaryGateway(null)
    clearAllSessionStates()
    clearNotifications()
    _resetSessionOwnerHintsForTests()
    $readOnlyStoredTranscripts.set(new Set())
    setConnection(null)
    setSessions([])
    vi.restoreAllMocks()
  })

  it('opens a Kanban worker transcript with messages read-only without Resume failed toast or retry latch', async () => {
    const id = 'worker-with-history'
    vi.mocked(getSession).mockResolvedValue(workerRow(id, 2))

    const storedMessages: SessionMessage[] = [
      { content: 'Investigate card t_123', role: 'user', row_id: 1, timestamp: 1 } as SessionMessage,
      { content: 'Running checks now.', role: 'assistant', row_id: 2, timestamp: 2 } as SessionMessage
    ]

    vi.mocked(getLatestSessionMessages).mockResolvedValue({ messages: storedMessages, session_id: id })

    const requestGateway = vi.fn(async (method: string) => {
      if (method === 'session.resume') {
        throw new JsonRpcGatewayError(`Session ${id} is a Kanban worker transcript.`, {
          code: KANBAN_WORKER_RESUME_REFUSED_CODE
        })
      }

      return {} as never
    })

    gateways.setPrimaryGateway({ connectionState: 'open', request: requestGateway } as never, 'default')

    let resume!: Resume
    render(
      <Harness
        onReady={ready => {
          resume = ready
        }}
        requestGateway={requestGateway}
      />
    )

    await act(() => resume(id, true))

    expect(isStoredTranscriptReadOnly(id)).toBe(true)
    expect(hasReadOnlyStoredTranscript(id)).toBe(true)
    expect($selectedStoredSessionId.get()).toBe(id)
    expect($activeSessionId.get()).toBeNull()
    expect($messages.get().map(chatMessageText)).toEqual(['Investigate card t_123', 'Running checks now.'])
    expect($resumeFailedSessionId.get()).toBeNull()
    expect($resumeReattachSessionId.get()).toBeNull()
    expect($resumeExhaustedSessionId.get()).toBeNull()
    expect($notifications.get()).toEqual([])
  })

  it('opens a 0-message Kanban worker transcript read-only without toast or retry latch', async () => {
    const id = 'worker-empty-transcript'
    vi.mocked(getSession).mockResolvedValue(workerRow(id, 0))
    vi.mocked(getLatestSessionMessages).mockResolvedValue({ messages: [], session_id: id })

    const requestGateway = vi.fn(async (method: string) => {
      if (method === 'session.resume') {
        throw new JsonRpcGatewayError(`Session ${id} is a Kanban worker transcript.`, {
          code: KANBAN_WORKER_RESUME_REFUSED_CODE
        })
      }

      return {} as never
    })

    gateways.setPrimaryGateway({ connectionState: 'open', request: requestGateway } as never, 'default')

    let resume!: Resume
    render(
      <Harness
        onReady={ready => {
          resume = ready
        }}
        requestGateway={requestGateway}
      />
    )

    await act(() => resume(id, true))

    expect(isStoredTranscriptReadOnly(id)).toBe(true)
    expect(hasReadOnlyStoredTranscript(id)).toBe(true)
    expect($selectedStoredSessionId.get()).toBe(id)
    expect($activeSessionId.get()).toBeNull()
    expect($messages.get()).toEqual([])
    expect($resumeFailedSessionId.get()).toBeNull()
    expect($resumeReattachSessionId.get()).toBeNull()
    expect($resumeExhaustedSessionId.get()).toBeNull()
    expect($notifications.get()).toEqual([])
  })

  it('falls through to the normal resume-failure path when the REST fallback also fails on 4132', async () => {
    const id = 'worker-rest-down'
    vi.mocked(getSession).mockResolvedValue(workerRow(id, 1))
    vi.mocked(getLatestSessionMessages).mockRejectedValue(new Error('503 backend unreachable'))

    const requestGateway = vi.fn(async (method: string) => {
      if (method === 'session.resume') {
        throw new JsonRpcGatewayError(`Session ${id} is a Kanban worker transcript.`, {
          code: KANBAN_WORKER_RESUME_REFUSED_CODE
        })
      }

      return {} as never
    })

    gateways.setPrimaryGateway({ connectionState: 'open', request: requestGateway } as never, 'default')

    let resume!: Resume
    render(
      <Harness
        onReady={ready => {
          resume = ready
        }}
        requestGateway={requestGateway}
      />
    )

    await act(() => resume(id, true))

    expect(isStoredTranscriptReadOnly(id)).toBe(false)
    expect($resumeFailedSessionId.get()).toBe(id)
    expect($notifications.get().length).toBeGreaterThan(0)
  })
})
