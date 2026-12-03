import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { useState } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { assistantTextPart, type ChatMessage } from '@/lib/chat-messages'
import { $activeGatewayProfile } from '@/store/profile'
import { $readOnlyStoredTranscripts, markStoredTranscriptReadOnly } from '@/store/read-only-transcript'
import {
  $activeSessionId,
  $awaitingResponse,
  $busy,
  $contextSuggestions,
  $currentCwd,
  $currentModel,
  $currentProvider,
  $freshDraftReady,
  $gatewayState,
  $messages,
  $selectedStoredSessionId,
  $sessions
} from '@/store/session'

const threadRenderState = vi.hoisted(() => ({ count: 0, loading: undefined as string | undefined }))

vi.mock('@/components/assistant-ui/thread', async () => {
  const React = await import('react')

  return {
    Thread: ({ loading }: { loading?: string }) => {
      threadRenderState.count += 1
      threadRenderState.loading = loading

      return React.createElement('div', { 'data-loading': loading ?? '', 'data-testid': 'thread' })
    }
  }
})

vi.mock('@/components/Backdrop', async () => {
  const React = await import('react')

  return { Backdrop: () => React.createElement('div', { 'data-testid': 'backdrop' }) }
})

vi.mock('@/components/prompt-overlays', () => ({ PromptOverlays: () => null }))
vi.mock('@/components/chat/vibe-hearts', () => ({ COMPOSER_HEART_CONFIG: {}, HeartField: () => null }))
vi.mock('@/lib/model-options', () => ({
  currentModelCapabilities: () => undefined,
  modelOptionsQueryKey: (...parts: unknown[]) => ['model-options', ...parts],
  requestModelOptions: vi.fn(async () => ({ models: [] }))
}))
vi.mock('./chat-drop-overlay', () => ({ ChatDropOverlay: () => null }))
vi.mock('./chat-switch-indicator', () => ({ ChatSwitchIndicator: () => null }))
vi.mock('./composer', () => ({ ChatBar: () => null, ChatBarFallback: () => null }))
vi.mock('./hooks/use-file-drop-zone', () => ({
  useFileDropZone: () => ({ dragKind: null, dropHandlers: {} })
}))
vi.mock('./sidebar/session-actions-menu', async () => {
  const React = await import('react')

  return {
    SessionActionsMenu: ({ children }: { children: React.ReactNode }) =>
      React.createElement('div', { 'data-testid': 'session-actions-menu' }, children)
  }
})

const { ChatView } = await import('./index')
const { PRIMARY_SESSION_VIEW, SessionViewProvider } = await import('./session-view')

function noticeChatProps() {
  return {
    gateway: null, maxVoiceRecordingSeconds: 120,
    onAddContextRef: vi.fn(), onAddUrl: vi.fn(), onAttachDroppedItems: vi.fn(),
    onAttachImageBlob: vi.fn(), onBranchInNewChat: vi.fn(), onCancel: vi.fn(),
    onDeleteSelectedSession: vi.fn(), onEdit: vi.fn(), onPasteClipboardImage: vi.fn(),
    onPickFiles: vi.fn(), onPickFolders: vi.fn(), onPickImages: vi.fn(), onReload: vi.fn(),
    onRemoveAttachment: vi.fn(), onRetryResume: vi.fn(), onSteer: vi.fn(), onSubmit: vi.fn(),
    onThreadMessagesChange: vi.fn(), onToggleSelectedPin: vi.fn(), onTranscribeAudio: vi.fn()
  }
}

function mountedNoticeChat(sessionId: string, tile = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const profile = process.env.HERMES_NOTICE_FIXTURE_PROFILE ?? 'default'

  const view = tile ? { ...PRIMARY_SESSION_VIEW, kind: 'tile' as const,
    $runtimeId: atom('tile-runtime'), $storedId: atom(sessionId) } : PRIMARY_SESSION_VIEW

  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[tile ? '/unrelated-primary' : `/${sessionId}`]}>
        <SessionViewProvider value={view}>
          <ChatView {...noticeChatProps()} {...(tile ? {
            modelOptionsOwnerConnectionId: 'tile-owner', modelOptionsProfile: profile
          } : {})} />
        </SessionViewProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function assistantMessage(id: string, text: string): ChatMessage {
  return {
    id,
    parts: [assistantTextPart(text)],
    role: 'assistant'
  }
}

describe('ChatView render isolation', () => {
  beforeEach(() => {
    threadRenderState.count = 0
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api: vi.fn() } })
    threadRenderState.loading = undefined
    $readOnlyStoredTranscripts.set(new Set())
    $activeSessionId.set('runtime-1')
    $awaitingResponse.set(false)
    $busy.set(false)
    $contextSuggestions.set([])
    $currentCwd.set('/work')
    $currentModel.set('test-model')
    $currentProvider.set('test-provider')
    $freshDraftReady.set(false)
    $gatewayState.set('closed')
    $messages.set([assistantMessage('assistant-1', 'Stable historical answer')])
    $selectedStoredSessionId.set('stored-1')
    $sessions.set([{ id: 'stored-1', message_count: 1, title: 'Stable chat' } as never])
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    $readOnlyStoredTranscripts.set(new Set())
    $activeSessionId.set(null)
    $awaitingResponse.set(false)
    $busy.set(false)
    $contextSuggestions.set([])
    $currentCwd.set('')
    $currentModel.set('')
    $currentProvider.set('')
    $freshDraftReady.set(false)
    $gatewayState.set('idle')
    $messages.set([])
    $selectedStoredSessionId.set(null)
    $sessions.set([])
  })

  it.each([false, true])('mounts real ChatView sideband with derived primary/tile ownership (tile=%s)', async tile => {
    $gatewayState.set('open')
    $activeGatewayProfile.set('default')
    const sessionId = tile ? 'tile-stored' : 'stored-1'

    const api = vi.spyOn(window.hermesDesktop, 'api').mockImplementation(async request => {
      expect(request.profile).toBe('default')
      expect(request.connectionId).toBe(tile ? 'tile-owner' : undefined)
      expect(request.path).toContain(`/api/sessions/${sessionId}/notices`)
      const owner = { session_id: sessionId, profile_name: 'default' }

      return request.method === 'POST'
        ? { ...owner, materialized_count: 1, cursors: { [sessionId]: 17 } }
        : { ...owner, notices: [{ event_id: 17, delivery_id: 1, session_id: sessionId,
          event_kind: 'card.completed', payload: { title: 'Done' } }], has_more: false, next_delivery_id: 1 }
    })

    const mounted = mountedNoticeChat(sessionId, tile)

    await waitFor(() => expect(mounted.container.querySelectorAll('[data-event-id="17"]')).toHaveLength(1))
    expect(api.mock.calls.map(([request]) => request.method ?? 'GET')).toEqual(['POST', 'GET'])
    expect($messages.get()).toEqual([assistantMessage('assistant-1', 'Stable historical answer')])
    expect(mounted.container.querySelector('[role="alert"]')).toBeNull()
  })

  it.skipIf(!process.env.HERMES_NOTICE_FIXTURE_ORIGIN)('composed authenticated gateway through actual ChatView mount and fresh remount', async () => {
    const origin = process.env.HERMES_NOTICE_FIXTURE_ORIGIN!
    const sessionId = process.env.HERMES_NOTICE_FIXTURE_SESSION!
    const expected = process.env.HERMES_NOTICE_FIXTURE_EVENT!
    const profile = process.env.HERMES_NOTICE_FIXTURE_PROFILE ?? 'default'
    $activeGatewayProfile.set(profile)
    $gatewayState.set('open')
    $selectedStoredSessionId.set(sessionId)
    $sessions.set([{ id: sessionId, message_count: 1, title: 'Composed' } as never])

    const api = vi.spyOn(window.hermesDesktop, 'api').mockImplementation(async request => {
      expect(request.profile).toBe(profile)

      const response = await fetch(`${origin}${request.path}`, {
        method: request.method ?? 'GET',
        headers: { Authorization: `Bearer ${process.env.HERMES_NOTICE_FIXTURE_TOKEN}`, 'Content-Type': 'application/json' },
        body: request.body === undefined ? undefined : JSON.stringify(request.body)
      })

      if (!response.ok) {throw new Error(`${response.status} ${await response.text()}`)}

      return response.json()
    })

    const mounted = mountedNoticeChat(sessionId)
    await waitFor(() => expect(mounted.container.querySelector(`[data-event-id="${expected}"]`)).not.toBeNull(), { timeout: 30_000 })
    expect(mounted.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
    mounted.unmount()
    const replay = mountedNoticeChat(sessionId, true)
    await waitFor(() => expect(replay.container.querySelector(`[data-event-id="${expected}"]`)).not.toBeNull(), { timeout: 30_000 })
    expect(replay.container.querySelectorAll('[data-event-id]')).toHaveLength(1)
    expect(api.mock.calls.map(([request]) => request.method ?? 'GET')).toEqual(['POST', 'GET', 'POST', 'GET'])
    expect(replay.container.querySelector('[role="alert"]')).toBeNull()
    expect($messages.get()).toEqual([assistantMessage('assistant-1', 'Stable historical answer')])
  })

  it('does not re-render chat history when an unrelated parent idle tick updates', () => {
    const props = {
      gateway: null,
      maxVoiceRecordingSeconds: 120,
      onAddContextRef: vi.fn(),
      onAddUrl: vi.fn(),
      onAttachDroppedItems: vi.fn(),
      onAttachImageBlob: vi.fn(),
      onBranchInNewChat: vi.fn(),
      onCancel: vi.fn(),
      onDeleteSelectedSession: vi.fn(),
      onEdit: vi.fn(),
      onPasteClipboardImage: vi.fn(),
      onPickFiles: vi.fn(),
      onPickFolders: vi.fn(),
      onPickImages: vi.fn(),
      onReload: vi.fn(),
      onRemoveAttachment: vi.fn(),
      onRetryResume: vi.fn(),
      onSteer: vi.fn(),
      onSubmit: vi.fn(),
      onThreadMessagesChange: vi.fn(),
      onToggleSelectedPin: vi.fn(),
      onTranscribeAudio: vi.fn()
    }

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } }
    })

    function ParentTickHarness() {
      const [tick, setTick] = useState(0)

      return (
        <QueryClientProvider client={queryClient}>
          <MemoryRouter initialEntries={['/stored-1']}>
            <button onClick={() => setTick(value => value + 1)} type="button">
              parent tick {tick}
            </button>
            <ChatView {...props} />
          </MemoryRouter>
        </QueryClientProvider>
      )
    }

    render(<ParentTickHarness />)

    expect(screen.getByTestId('thread')).toBeTruthy()
    expect(threadRenderState.count).toBe(1)

    fireEvent.click(screen.getByRole('button', { name: /parent tick/i }))

    // memo(ChatView) with stable props must absorb the parent's idle tick —
    // the transcript (Thread) must not re-render. This is PR #38470's contract.
    expect(threadRenderState.count).toBe(1)
  })

  it('clears the session spinner reactively when a 0-message Kanban worker session settles read-only', () => {
    $activeSessionId.set(null)
    $messages.set([])
    $selectedStoredSessionId.set('worker-empty')
    $sessions.set([])

    const props = {
      gateway: null,
      maxVoiceRecordingSeconds: 120,
      onAddContextRef: vi.fn(),
      onAddUrl: vi.fn(),
      onAttachDroppedItems: vi.fn(),
      onAttachImageBlob: vi.fn(),
      onBranchInNewChat: vi.fn(),
      onCancel: vi.fn(),
      onDeleteSelectedSession: vi.fn(),
      onEdit: vi.fn(),
      onPasteClipboardImage: vi.fn(),
      onPickFiles: vi.fn(),
      onPickFolders: vi.fn(),
      onPickImages: vi.fn(),
      onReload: vi.fn(),
      onRemoveAttachment: vi.fn(),
      onRetryResume: vi.fn(),
      onSteer: vi.fn(),
      onSubmit: vi.fn(),
      onThreadMessagesChange: vi.fn(),
      onToggleSelectedPin: vi.fn(),
      onTranscribeAudio: vi.fn()
    }

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } }
    })

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/worker-empty']}>
          <ChatView {...props} />
        </MemoryRouter>
      </QueryClientProvider>
    )

    expect(threadRenderState.loading).toBe('session')

    act(() => {
      markStoredTranscriptReadOnly('worker-empty')
    })

    expect(threadRenderState.loading).toBeUndefined()
  })
})
