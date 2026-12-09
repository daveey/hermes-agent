import { AssistantRuntimeProvider, type ThreadMessageLike, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import { en } from '@/i18n/en'
import { mainComposerScope } from '@/store/composer'
import { $cronRunReadOnlyVerdicts, $readOnlyStoredTranscripts, markStoredTranscriptReadOnly, recordCronRunVerdict } from '@/store/read-only-transcript'
import { $sessions, resolveComposerSessionKey } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import { RICH_INPUT_SLOT } from './rich-editor'
import { placeCaretAtEnd } from './test-utils'

import { ChatBar } from './index'

function Harness({ id, onSubmit }: { id: string; onSubmit: (text: string) => Promise<boolean> }) {
  const runtime = useExternalStoreRuntime({
    convertMessage: (message: ThreadMessageLike) => message,
    isRunning: false,
    messages: [] as ThreadMessageLike[],
    onNew: async () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <MemoryRouter>
        <I18nProvider configClient={null} initialLocale="en">
          <ChatBar
            busy={false}
            disabled={false}
            gateway={null}
            onCancel={vi.fn()}
            onSteer={vi.fn()}
            onSubmit={onSubmit}
            queueSessionKey={resolveComposerSessionKey(id, $sessions.get())}
            state={{ model: { canSwitch: false, model: '', provider: '' }, tools: { enabled: false, label: '' }, voice: { enabled: false, active: false } }}
            storedTranscriptId={id}
          />
        </I18nProvider>
      </MemoryRouter>
    </AssistantRuntimeProvider>
  )
}

beforeEach(() => {
  $sessions.set([])
  $readOnlyStoredTranscripts.set(new Set())
  $cronRunReadOnlyVerdicts.set(new Map())
})

afterEach(() => {
  cleanup()
  $sessions.set([])
  mainComposerScope.clear()
  $readOnlyStoredTranscripts.set(new Set())
  $cronRunReadOnlyVerdicts.set(new Map())
})

describe('read-only transcript composer', () => {
  it.each(['card_sess_t_123__g12', 'orphan-tip'])('uses the actual read-only tip for compressed %s, not its draft root', id => {
    $sessions.set([makeSessionInfo({ id, _lineage_root_id: 'draft-root', _lineage_ids: ['draft-root', id] })])
    markStoredTranscriptReadOnly(id)
    const { container } = render(<Harness id={id} onSubmit={vi.fn(async () => true)} />)
    const editor = container.querySelector<HTMLElement>(`[data-slot="${RICH_INPUT_SLOT}"]`)!
    expect(resolveComposerSessionKey(id, $sessions.get())).toBe('draft-root')
    expect(editor.getAttribute('data-placeholder')).toBe(id.startsWith('card_sess_') ? en.desktop.cardSteeringPlaceholder : en.desktop.readOnlyTranscriptSendBlocked)
    expect(editor.getAttribute('contenteditable')).toBe(id.startsWith('card_sess_') ? 'true' : 'false')
  })

  it.each(['card_sess_t_123', 'card_sess_t_123__g3'])('labels %s as card guidance and sends Enter through submit', async id => {
    markStoredTranscriptReadOnly(id)
    const submit = vi.fn(async () => true)
    const { container } = render(<Harness id={id} onSubmit={submit} />)
    const editor = container.querySelector<HTMLElement>(`[data-slot="${RICH_INPUT_SLOT}"]`)!
    expect(editor.getAttribute('data-placeholder')).toBe(en.desktop.cardSteeringPlaceholder)
    expect(editor.getAttribute('contenteditable')).toBe('true')
    await act(async () => {
      editor.textContent = 'Please investigate the race'
      placeCaretAtEnd(editor)
      fireEvent.input(editor)
      fireEvent.keyDown(editor, { key: 'Enter' })
    })
    await waitFor(() => expect(submit).toHaveBeenCalledWith('Please investigate the race', expect.any(Object)))
  })

  it.each(['orphan', 'cron-zombie'])('disables %s before typing and never submits Enter', async id => {
    if (id === 'cron-zombie') { recordCronRunVerdict(id, true) } else { markStoredTranscriptReadOnly(id) }
    const submit = vi.fn(async () => true)
    const { container } = render(<Harness id={id} onSubmit={submit} />)
    const editor = container.querySelector<HTMLElement>(`[data-slot="${RICH_INPUT_SLOT}"]`)!
    expect(editor.getAttribute('contenteditable')).toBe('false')
    expect(editor.getAttribute('aria-disabled')).toBe('true')
    expect(editor.getAttribute('data-placeholder')).toBe(en.desktop.readOnlyTranscriptSendBlocked)
    fireEvent.keyDown(editor, { key: 'Enter' })
    expect(submit).not.toHaveBeenCalled()
  })
})
