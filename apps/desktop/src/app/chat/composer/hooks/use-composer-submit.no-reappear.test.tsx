import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { textPart } from '@/lib/chat-messages'
import { createClientSessionState } from '@/lib/chat-runtime'
import { clearSessionDraft, mainComposerScope, requestComposerDraftSync, takeSessionDraft } from '@/store/composer'
import { resetRefusedSendsForTests } from '@/store/refused-sends'
import { $sessionStates } from '@/store/session-states'

import { DRAFT_PERSIST_DEBOUNCE_MS, type QueueEditState } from '../composer-utils'
import { composerPlainText, RICH_INPUT_SLOT } from '../rich-editor'

import { useComposerDraft } from './use-composer-draft'
import { useComposerSubmit } from './use-composer-submit'

const runtime = vi.hoisted(() => {
  let text = ''
  const listeners = new Set<() => void>()

  const setText = vi.fn((next: string) => {
    text = next
    listeners.forEach(listener => listener())
  })

  return {
    composer: { setText },
    getState: () => ({ text }),
    reset: () => {
      text = ''
      listeners.clear()
      setText.mockClear()
    },
    subscribe: (listener: () => void) => {
      listeners.add(listener)

      return () => listeners.delete(listener)
    }
  }
})

vi.mock('@assistant-ui/react', () => ({
  useAui: () => ({ composer: () => runtime.composer }),
  useAuiState: (selector: (state: { composer: { text: string } }) => unknown) =>
    selector({ composer: runtime.getState() }),
  useComposerRuntime: () => runtime
}))

const SCOPE = 'no-reappear-session'
const OTHER = 'no-reappear-other'
const RUNTIME = 'no-reappear-runtime'
const queueEditRef = { current: null as QueueEditState | null }

let submitDraft: () => void
let onSubmitImpl: (text: string) => Promise<boolean>

function Harness({ scope = SCOPE, runtimeId = RUNTIME }: { scope?: string; runtimeId?: string }) {
  const draft = useComposerDraft({
    activeQueueSessionKey: scope,
    focusKey: null,
    inputDisabled: false,
    queueEditRef,
    sessionId: runtimeId
  })

  const submit = useComposerSubmit({
    ...draft,
    activeQueueSessionKey: scope,
    attachments: [],
    busy: false,
    disabled: false,
    drainNextQueued: async () => false,
    exitQueuedEdit: () => false,
    inputDisabled: false,
    onCancel: () => {},
    onSteer: async () => true,
    onSteerHidden: async () => true,
    onSubmit: text => onSubmitImpl(text),
    queueCurrentDraft: () => false,
    queueEdit: null,
    queuedPrompts: [],
    sessionId: runtimeId
  })

  submitDraft = submit.submitDraft

  return (
    <div
      contentEditable
      data-slot={RICH_INPUT_SLOT}
      data-testid="editor"
      ref={draft.editorRef}
      suppressContentEditableWarning
    />
  )
}

function typeAndSave(editor: HTMLElement, text: string) {
  editor.textContent = text
  editor.dispatchEvent(new Event('input', { bubbles: true }))
  act(() => {
    runtime.composer.setText(text)
  })
  act(() => void vi.advanceTimersByTime(DRAFT_PERSIST_DEBOUNCE_MS + 50))
}

describe('submitted prompt never reappears in the composer while the session is running', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    runtime.reset()
    $sessionStates.set({})
    resetRefusedSendsForTests()
    onSubmitImpl = () => new Promise<boolean>(() => {})
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    mainComposerScope.clear()
    clearSessionDraft(SCOPE)
    clearSessionDraft(OTHER)
    $sessionStates.set({})
    resetRefusedSendsForTests()
  })

  it('clears the persisted draft stash immediately on submit so a reload sync or scope swap mid-flight cannot paint it back', () => {
    const { getByTestId, rerender } = render(<Harness />)
    const editor = getByTestId('editor')

    typeAndSave(editor, 'check why kanban_show is slow')
    expect(takeSessionDraft(SCOPE).text).toBe('check why kanban_show is slow')

    // Press Enter while onSubmit is still in flight (no debounce advance yet).
    act(() => submitDraft())
    expect(composerPlainText(editor).trim()).toBe('')
    expect(takeSessionDraft(SCOPE).text).toBe('')

    // A draft reload sync (e.g. HUD handoff) or quick scope bounce mid-flight must not bring the sent prompt back.
    act(() => requestComposerDraftSync('reload', 'main'))
    expect(composerPlainText(editor).trim()).toBe('')

    rerender(<Harness runtimeId={OTHER} scope={OTHER} />)
    rerender(<Harness runtimeId={RUNTIME} scope={SCOPE} />)
    expect(composerPlainText(editor).trim()).toBe('')
  })

  it('does not restore the sent prompt when a late submit rejection arrives after the session is already actively running that turn', async () => {
    let settle!: (accepted: boolean) => void
    onSubmitImpl = () =>
      new Promise<boolean>(resolve => {
        settle = resolve
      })

    const { getByTestId } = render(<Harness />)
    const editor = getByTestId('editor')
    const sent = 'inspect kanban_show right now'

    typeAndSave(editor, sent)
    act(() => submitDraft())
    expect(composerPlainText(editor).trim()).toBe('')

    // Hub accepted the turn and pushed live state: busy=true with this user turn at the tail.
    act(() => {
      $sessionStates.set({
        [RUNTIME]: {
          ...createClientSessionState(SCOPE, [
            { id: 'user-1', role: 'user', parts: [textPart(sent)] },
            { id: 'assistant-1', role: 'assistant', parts: [textPart('Running kanban_show...')] }
          ]),
          busy: true,
          awaitingResponse: true
        }
      })
    })

    // A late timeout / rejection on the RPC must NOT push the already-running prompt back into the composer.
    await act(async () => settle(false))
    expect(composerPlainText(editor).trim()).toBe('')
    expect(takeSessionDraft(SCOPE).text).toBe('')
  })

  it('still restores the prompt on a genuine submit failure when the session is NOT running it', async () => {
    let settle!: (accepted: boolean) => void
    onSubmitImpl = () =>
      new Promise<boolean>(resolve => {
        settle = resolve
      })

    const { getByTestId } = render(<Harness />)
    const editor = getByTestId('editor')
    const unsent = 'please do not lose my words'

    typeAndSave(editor, unsent)
    act(() => submitDraft())
    expect(composerPlainText(editor).trim()).toBe('')

    await act(async () => settle(false))
    expect(composerPlainText(editor).trim()).toBe(unsent)
    expect(takeSessionDraft(SCOPE).text).toBe(unsent)
  })

  it('does not offer a refused send back into the composer while the session is actively busy', () => {
    const { getByTestId } = render(<Harness />)
    const editor = getByTestId('editor')

    act(() => {
      $sessionStates.set({
        [RUNTIME]: {
          ...createClientSessionState(SCOPE, [
            { id: 'user-1', role: 'user', parts: [textPart('old refused words')] },
            { id: 'err-1', role: 'assistant', parts: [], error: 'session busy', refusedSend: true }
          ]),
          busy: true,
          awaitingResponse: true
        }
      })
    })

    expect(composerPlainText(editor).trim()).toBe('')
  })
})
