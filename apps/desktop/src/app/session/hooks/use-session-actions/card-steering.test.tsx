import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { hermesApi, setApiRequestConnection, setApiRequestProfile } from '@/api/client'
import { en } from '@/i18n/en'
import { type ChatMessage, chatMessageText } from '@/lib/chat-messages'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $cronRunReadOnlyVerdicts, $readOnlyStoredTranscripts, isStoredTranscriptReadOnly, markStoredTranscriptReadOnly, recordCronRunVerdict } from '@/store/read-only-transcript'
import { $sessions, _resetSessionOwnerHintsForTests, setSessionOwnerHint } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import { useSubmitPrompt } from '../use-prompt-actions/submit'

vi.mock('@/api/client', async original => ({
  ...await original<Record<string, unknown>>(),
  hermesApi: vi.fn()
}))

function harness(id: string, runtime: string | null = null, route: string | null = null) {
  let messages: ChatMessage[] = []
  const selected = { current: id as string | null }
  const requestGateway = vi.fn()
  const create = vi.fn()
  const resume = vi.fn()
  const update = vi.fn((_runtime, updater) => {
    const next = updater({ ...createClientSessionState(id), messages })
    messages = next.messages

    return next
  })
  const { result } = renderHook(() => useSubmitPrompt({
    activeSessionIdRef: { current: runtime },
    busyRef: { current: false },
    copy: en.desktop,
    createBackendSessionForSend: create,
    getRoutedStoredSessionId: () => route,
    getRuntimeIdForStoredSession: () => runtime,
    getRouteToken: () => 'route',
    requestGateway,
    runtimeIdByStoredSessionIdRef: { current: new Map() },
    resumeStoredSession: resume,
    selectedStoredSessionIdRef: selected,
    syncAttachmentsForSubmit: vi.fn(),
    updateSessionState: update,
    scope: {
      readAttachments: () => [],
      patchAttachment: vi.fn(),
      removeAttachments: vi.fn(),
      setAwaitingResponse: vi.fn(),
      setBusy: vi.fn(),
      setMessages: updater => { messages = updater(messages) }
    }
  }))

  return { submit: result.current, messages: () => messages, selected, requestGateway, create, resume, update }
}

beforeEach(() => {
  vi.mocked(hermesApi).mockReset()
  vi.mocked(hermesApi).mockResolvedValue({ ok: true, card_id: 't_123', mode: 'comment_steered' })
  $readOnlyStoredTranscripts.set(new Set())
  $cronRunReadOnlyVerdicts.set(new Map())
  clearNotifications()
  _resetSessionOwnerHintsForTests()
  $sessions.set([])
  for (const id of ['card_sess_t_123', 'card_sess_t_123__g12']) {
    setSessionOwnerHint(id, { connectionId: 'local', profile: 'default' })
  }
})

afterEach(() => {
  cleanup()
  $readOnlyStoredTranscripts.set(new Set())
  $cronRunReadOnlyVerdicts.set(new Map())
  _resetSessionOwnerHintsForTests()
  $sessions.set([])
  setApiRequestConnection(null)
  setApiRequestProfile(null)
})

describe('read-only card steering submit', () => {
  it('refuses guidance composed for a different card after delayed middleware', async () => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    const h = harness('card_sess_t_123')
    expect(await h.submit('guidance for the previous card', { composerScope: 'card_sess_t_other' })).toBe(false)
    expect(hermesApi).not.toHaveBeenCalled()
    expect(h.messages()).toEqual([])
    expect(h.requestGateway).not.toHaveBeenCalled()
  })

  it('accepts matching lineage-root composer scope after transcript compression', async () => {
    const id = 'card_sess_t_123__g12'
    $sessions.set([makeSessionInfo({ id, _lineage_root_id: 'card_sess_t_123', _lineage_ids: ['card_sess_t_123', id] })])
    markStoredTranscriptReadOnly(id)
    const h = harness(id)
    expect(await h.submit('same card', { composerScope: 'card_sess_t_123' })).toBe(true)
    expect(hermesApi).toHaveBeenCalledTimes(1)
  })

  it.each([undefined, 'worker'])('refuses unproven owner %s instead of posting to the ambient backend', async owner => {
    const id = 'card_sess_t_123'
    _resetSessionOwnerHintsForTests()
    if (owner) { $sessions.set([makeSessionInfo({ id, profile: owner })]) }
    setApiRequestConnection('unrelated-backend')
    setApiRequestProfile('unrelated-profile')
    markStoredTranscriptReadOnly(id)
    const h = harness(id)
    expect(await h.submit('do not misroute')).toBe(false)
    expect(hermesApi).not.toHaveBeenCalled()
    expect(h.messages()).toEqual([])
    expect(h.requestGateway).not.toHaveBeenCalled()
    expect(h.create).not.toHaveBeenCalled()
    expect(h.resume).not.toHaveBeenCalled()
    expect($notifications.get().at(-1)?.message).toBe(en.desktop.cardSteeringFailed)
  })

  it.each(['card_sess_t_123', 'card_sess_t_123__g12'])('steers %s, paints guidance and never starts a second writer', async id => {
    markStoredTranscriptReadOnly(id)
    const h = harness(id)
    let accepted = false
    await act(async () => { accepted = await h.submit('  Please check the tests  ') })
    expect(accepted).toBe(true)
    expect(hermesApi).toHaveBeenCalledWith(expect.objectContaining({
      path: '/api/plugins/session-panel/steer-card', method: 'POST',
      body: { card_id: 't_123', text: 'Please check the tests', actor: 'human:desktop' }
    }))
    expect(h.messages().map(chatMessageText)).toEqual(['Please check the tests'])
    expect(h.requestGateway).not.toHaveBeenCalled()
    expect(h.create).not.toHaveBeenCalled()
    expect(h.resume).not.toHaveBeenCalled()
    expect(isStoredTranscriptReadOnly(id)).toBe(true)
    expect($notifications.get().at(-1)?.message).toBe(en.desktop.cardSteeringSent)
  })

  it('pins the explicit remote owner and paints only the target tile', async () => {
    const id = 'card_sess_t_123__g2'
    markStoredTranscriptReadOnly(id)
    setSessionOwnerHint(id, { connectionId: 'remote', profile: 'work', targetProfile: 'worker' })
    const h = harness('other', 'read-only:tile')
    await act(async () => { expect(await h.submit('guidance', { storedSessionId: id, sessionId: 'read-only:tile' })).toBe(true) })
    expect(hermesApi).toHaveBeenCalledWith(expect.objectContaining({ connectionId: 'remote', profile: 'worker' }))
    expect(h.update).toHaveBeenCalledWith('read-only:tile', expect.any(Function), id)
    expect(h.requestGateway).not.toHaveBeenCalled()
  })

  it('uses the routed card when the selected session is stale', async () => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    const h = harness('previous', null, 'card_sess_t_123')
    expect(await h.submit('routed guidance')).toBe(true)
    expect(h.messages()).toEqual([])
    expect(h.requestGateway).not.toHaveBeenCalled()
  })

  it.each([new Error('404 plugin missing'), new Error('503 unavailable'), new Error('timeout')])('rolls back on %s without replaying POST', async error => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    vi.mocked(hermesApi).mockRejectedValue(error)
    const h = harness('card_sess_t_123')
    expect(await h.submit('keep my draft')).toBe(false)
    expect(h.messages()).toEqual([])
    expect(hermesApi).toHaveBeenCalledTimes(1)
    expect(h.requestGateway).not.toHaveBeenCalled()
    expect($notifications.get().at(-1)?.message).toBe(en.desktop.cardSteeringFailed)
  })

  it.each([{ ok: false }, { ok: true, card_id: 'wrong', mode: 'comment_steered' }, null])('does not claim acceptance for an invalid receipt %s', async receipt => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    vi.mocked(hermesApi).mockResolvedValue(receipt)
    const h = harness('card_sess_t_123')
    expect(await h.submit('guidance')).toBe(false)
    expect(h.messages()).toEqual([])
  })

  it('paints while pending, suppresses duplicate Enter and cannot roll back another foreground chat', async () => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    let reject!: (error: Error) => void
    vi.mocked(hermesApi).mockReturnValue(new Promise((_resolve, fail) => { reject = fail }))
    const h = harness('card_sess_t_123')
    const sending = h.submit('pending guidance')
    expect(h.messages().map(chatMessageText)).toEqual(['pending guidance'])
    expect(await h.submit('second Enter')).toBe(false)
    h.selected.current = 'other'
    reject(new Error('connection lost'))
    expect(await sending).toBe(false)
    expect(hermesApi).toHaveBeenCalledTimes(1)
    // No view-scoped rollback is published into the newly selected conversation.
    expect(h.messages().map(chatMessageText)).toEqual(['pending guidance'])
  })

  it.each(['orphan', 'cron-zombie'])('preserves the non-card read-only block for %s', async id => {
    if (id === 'cron-zombie') { recordCronRunVerdict(id, true) } else { markStoredTranscriptReadOnly(id) }
    const h = harness(id)
    expect(await h.submit('must not write')).toBe(false)
    expect(vi.mocked(hermesApi).mock.calls.some(([request]) => request.method === 'POST')).toBe(false)
    expect(h.requestGateway).not.toHaveBeenCalled()
    expect($notifications.get().at(-1)?.message).toBe(en.desktop.readOnlyTranscriptSendBlocked)
  })

  it('rejects attachments and empty guidance without losing them or creating a runtime', async () => {
    markStoredTranscriptReadOnly('card_sess_t_123')
    const h = harness('card_sess_t_123')
    expect(await h.submit('   ')).toBe(false)
    expect(await h.submit('image guidance', { attachments: [{ id: 'image', kind: 'image', label: 'pic' }] })).toBe(false)
    expect(hermesApi).not.toHaveBeenCalled()
    expect(h.create).not.toHaveBeenCalled()
    expect($notifications.get().at(-1)?.message).toBe(en.desktop.cardSteeringTextOnly)
  })
})
