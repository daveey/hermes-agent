import { JsonRpcGatewayError } from '@hermes/shared'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import {
  $parkedQueueSessions,
  $queuedPromptsBySession,
  enqueueQueuedPrompt,
  getQueuedPrompts,
  MAX_AUTO_DRAIN_ATTEMPTS
} from '@/store/composer-queue'
import { $notifications, clearNotifications } from '@/store/notifications'

import { actRender, Harness, type HarnessHandle, RUNTIME_SESSION_ID } from './index-test-utils'
import { writePreparedSubmission } from './prepared-submissions'
import { clearStoredJournal, storedJournal } from './prepared-submissions-test-utils'
import { clearSingleFlightSessionResumeState } from './single-flight-resume'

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

beforeEach(() => {
  clearSingleFlightSessionResumeState()
  clearStoredJournal()
  clearNotifications()
  // The queue persists to storage and merges with it on every write: clear both.
  window.localStorage.removeItem('hermes.desktop.composerQueue.v1')
  $queuedPromptsBySession.set({})
  $parkedQueueSessions.set({})
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

type Submits = Array<Record<string, unknown>>

const identityless = (submits: Submits) => submits.filter(params => !('submission_id' in params))

const render = async (requestGateway: (method: string, params?: Record<string, unknown>) => Promise<never>) => {
  let handle: HarnessHandle | null = null

  await actRender(
    <Harness
      onReady={h => (handle = h)}
      rawAdmissionReceipts
      refreshSessions={async () => undefined}
      requestGateway={requestGateway as never}
    />
  )

  return handle! as HarnessHandle
}

const notices = () => $notifications.get().map(n => n.message)

describe('retained sends reaching a legacy backend', () => {
  it('halts an unknown identityless queue send before returning to the queue claim holder', async () => {
    const submits: Submits = []

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

      throw new Error('acknowledgement lost')
    })

    enqueueQueuedPrompt(RUNTIME_SESSION_ID, { id: 'first-unknown', text: 'resume', attachments: [] })
    expect(await handle.submitText('resume', { submission_id: 'first-unknown', fromQueue: true })).toBe(false)
    expect(identityless(submits)).toHaveLength(1)
    // Halted inside this send, i.e. while the caller still holds the queue claim.
    expect(getQueuedPrompts(RUNTIME_SESSION_ID)[0].legacyUnconfirmed).toBe(true)
    expect(getQueuedPrompts(RUNTIME_SESSION_ID)[0].drainFailures).toBeGreaterThanOrEqual(MAX_AUTO_DRAIN_ATTEMPTS)
    expect($parkedQueueSessions.get()[RUNTIME_SESSION_ID]).toBe(true)
    expect(storedJournal()).toEqual({})
    expect(notices()).toEqual([en.promptNotices.legacySendUnconfirmed])
  })

  it('keeps the prepared identity when an unknown identityless queue send has no exact queue entry', async () => {
    const submits: Submits = []

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

      throw new Error('acknowledgement lost')
    })

    enqueueQueuedPrompt(RUNTIME_SESSION_ID, { id: 'other-entry', text: 'resume', attachments: [] })
    expect(await handle.submitText('resume', { submission_id: 'no-such-entry', fromQueue: true })).toBe(false)
    // Not retired: nothing halted, so the identity must stay to refuse any later replay.
    expect(Object.values(storedJournal())).toHaveLength(1)
    expect(Object.values(storedJournal())[0]).toMatchObject({ id: 'no-such-entry', legacyAttempted: true })
    expect(getQueuedPrompts(RUNTIME_SESSION_ID)[0].legacyUnconfirmed).toBeUndefined()
    expect(notices()).not.toContain(en.promptNotices.legacySendUnconfirmed)
    expect(identityless(submits)).toHaveLength(1)
  })

  it.each([4000, 4094])('retries a definitely refused retained send identityless after %s', async code => {
    let legacy = false
    const submits: Submits = []

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (!legacy) { throw new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } }) }

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code }) }

      return { status: 'streaming' } as never
    })

    expect(await handle.submitText('resume', { submission_id: 'retained-refused' })).toBe(false)
    expect(Object.values(storedJournal())[0].outcome).toBe('refused')
    legacy = true
    clearNotifications()
    expect(await handle.submitText('resume', { submission_id: 'retained-refused', fromQueue: true })).toBe(true)
    expect(submits).toHaveLength(3)
    expect(submits[2]).not.toHaveProperty('submission_id')
    expect(storedJournal()).toEqual({})
    expect($notifications.get()).toEqual([])
  })

  it.each(['unknown', 'earlierUnknown', 'legacyAttempted'] as const)(
    'retires %s without replay and durably stops the queued retry',
    async uncertainty => {
      let legacy = false
      const submits: Submits = []

      const handle = await render(async (method, params) => {
        if (method !== 'prompt.submit') { return {} as never }
        submits.push(params!)

        if (!legacy) { throw new Error('acknowledgement lost') }

        if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

        return { status: 'streaming' } as never
      })

      expect(await handle.submitText('resume', { submission_id: 'uncertain-queue' })).toBe(false)
      const [key, entry] = Object.entries(storedJournal())[0]

      if (uncertainty === 'earlierUnknown') {
        await writePreparedSubmission(key, { ...entry, outcome: 'refused', earlierUnknown: true })
      }

      if (uncertainty === 'legacyAttempted') { await writePreparedSubmission(key, { ...entry, legacyAttempted: true }) }
      enqueueQueuedPrompt(RUNTIME_SESSION_ID, { id: 'uncertain-queue', text: 'resume', attachments: [] })
      legacy = true
      clearNotifications()
      const before = submits.length
      expect(await handle.submitText('resume', { submission_id: 'uncertain-queue', fromQueue: true })).toBe(false)
      // Never offered identityless: an unknown earlier attempt may have been admitted.
      expect(submits.slice(before).every(p => p.submission_id === 'uncertain-queue')).toBe(true)
      expect(submits.length - before).toBe(uncertainty === 'legacyAttempted' ? 0 : 1)
      expect(storedJournal()).toEqual({})
      expect(getQueuedPrompts(RUNTIME_SESSION_ID)[0].legacyUnconfirmed).toBe(true)
      expect(getQueuedPrompts(RUNTIME_SESSION_ID)[0].drainFailures).toBeGreaterThanOrEqual(MAX_AUTO_DRAIN_ATTEMPTS)
      expect($parkedQueueSessions.get()[RUNTIME_SESSION_ID]).toBe(true)
      expect(notices()).toEqual([en.promptNotices.legacySendUnconfirmed])
      expect(handle.state().messages.flatMap(m => (m.error ? [m.error] : [])).join(' ')).not.toContain('unknown submission_id')
    }
  )

  it('keeps an uncertain retained identity when its exact queue entry cannot be halted', async () => {
    const submits: Submits = []
    let legacy = false

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (!legacy) { throw new Error('acknowledgement lost') }

      throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 })
    })

    expect(await handle.submitText('resume', { submission_id: 'unhaltable' })).toBe(false)
    legacy = true
    clearNotifications()
    // No queue entry carries this identity: the halt cannot be proven, so the identity is not retired.
    expect(await handle.submitText('resume', { submission_id: 'unhaltable', fromQueue: true })).toBe(false)
    expect(identityless(submits)).toHaveLength(0)
    expect(Object.values(storedJournal())).toHaveLength(1)
    expect(Object.values(storedJournal())[0]).toMatchObject({ id: 'unhaltable' })
    expect(notices()).not.toContain(en.promptNotices.legacySendUnconfirmed)
  })

  it('does not downgrade a replay that follows an unanswered attempt of the same send', async () => {
    const submits: Submits = []

    const handle = await render(async (method, params) => {
      if (method === 'session.resume') { return { session_id: RUNTIME_SESSION_ID } as never }

      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (submits.length === 1) { throw new Error('request timed out: prompt.submit') }

      throw new JsonRpcGatewayError('capability refused', { code: 4094 })
    })

    expect(await handle.submitText('maybe admitted', { submission_id: 'replayed' })).toBe(false)
    expect(identityless(submits)).toHaveLength(0)
    expect(submits.every(p => p.submission_id === 'replayed')).toBe(true)
    expect(storedJournal()).toEqual({})
    expect(notices()).toEqual([en.promptNotices.legacySendUnconfirmed])
  })

  it('allows resending after a legacy identityless send gets a definite 4090 SESSION_NOT_OWNED refusal', async () => {
    const submits: Submits = []
    let owned = false

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

      if (!owned) { throw new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } }) }

      return { status: 'streaming' } as never
    })

    expect(await handle.submitText('resume', { submission_id: 'refused-not-owned' })).toBe(false)
    expect(Object.values(storedJournal())[0]).toMatchObject({ legacyAttempted: false, outcome: 'refused' })

    owned = true
    clearNotifications()
    expect(await handle.submitText('resume', { submission_id: 'refused-not-owned' })).toBe(true)
    expect(identityless(submits)).toHaveLength(2)
    expect(storedJournal()).toEqual({})
    expect(notices()).not.toContain(en.promptNotices.legacySendUnconfirmed)
  })

  it('heals a pre-fix refused entry that left legacyAttempted true and allows resending', async () => {
    const submits: Submits = []
    let owned = false

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

      if (!owned) { throw new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } }) }

      return { status: 'streaming' } as never
    })

    expect(await handle.submitText('resume', { submission_id: 'pre-fix-poisoned' })).toBe(false)
    const [key, entry] = Object.entries(storedJournal())[0]
    // Simulate a record persisted by an earlier build before definite refusals cleared legacyAttempted.
    await writePreparedSubmission(key, { ...entry, legacyAttempted: true, outcome: 'refused', earlierUnknown: false })

    owned = true
    clearNotifications()
    expect(await handle.submitText('resume', { submission_id: 'pre-fix-poisoned' })).toBe(true)
    expect(identityless(submits)).toHaveLength(2)
    expect(storedJournal()).toEqual({})
    expect(notices()).not.toContain(en.promptNotices.legacySendUnconfirmed)
  })

  it('still retires a pre-fix refused legacyAttempted entry when earlierUnknown is true', async () => {
    const submits: Submits = []

    const handle = await render(async (method, params) => {
      if (method !== 'prompt.submit') { return {} as never }
      submits.push(params!)

      if (params?.submission_id) { throw new JsonRpcGatewayError('unknown submission_id', { code: 4000 }) }

      throw new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } })
    })

    expect(await handle.submitText('resume', { submission_id: 'earlier-unknown-poisoned' })).toBe(false)
    const [key, entry] = Object.entries(storedJournal())[0]
    await writePreparedSubmission(key, { ...entry, legacyAttempted: true, outcome: 'refused', earlierUnknown: true })

    clearNotifications()
    const before = submits.length
    expect(await handle.submitText('resume', { submission_id: 'earlier-unknown-poisoned' })).toBe(false)
    expect(submits).toHaveLength(before)
    expect(storedJournal()).toEqual({})
    expect(notices()).toEqual([en.promptNotices.legacySendUnconfirmed])
  })
})

describe('a current `hermes serve` backend', () => {
  it('a current `hermes serve` admits the identity itself: one send, no identityless retry', async () => {
    // tui_gateway/prompt_submissions.py: the sidecar accepts `submission_id` and answers the
    // canonical receipt, so the 4000 -> sendIdentityless fallback is never taken.
    const submits: Array<Record<string, unknown>> = []

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method !== 'prompt.submit') {return {} as never}
      submits.push(params!)

      return { status: 'started', submission_id: params!.submission_id } as never
    })

    let handle: HarnessHandle | null = null
    await actRender(
      <Harness onReady={h => (handle = h)} rawAdmissionReceipts refreshSessions={async () => undefined} requestGateway={requestGateway} />
    )
    expect(await handle!.submitText('hi serve')).toBe(true)
    expect(submits).toHaveLength(1)
    expect(submits[0]).toMatchObject({ text: 'hi serve', submission_id: expect.any(String) })
  })
})
