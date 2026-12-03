import { JsonRpcGatewayError } from '@hermes/shared'
import { beforeEach, expect, it, vi } from 'vitest'

import { $parkedQueueSessions, $queuedPromptsBySession, enqueueQueuedPrompt } from '@/store/composer-queue'
import { pageStorage } from '@/test/page-storage'

import { isDefiniteSubmitRefusal, LegacySendUnconfirmed, legacySubmissionPolicy } from './legacy-submission-policy'
import {
  isLegacyUnconfirmed,
  PREPARED_SUBMISSION_TTL_MS,
  type PreparedSubmission,
  readPreparedSubmission,
  writePreparedSubmission
} from './prepared-submissions'

const prepared = (overrides: Partial<PreparedSubmission> = {}): PreparedSubmission => ({
  id: 'input',
  text: 'resume',
  attachments: [],
  params: {},
  owner: null,
  ...overrides
})

beforeEach(() => {
  localStorage.clear()
  $queuedPromptsBySession.set({})
  $parkedQueueSessions.set({})
  vi.restoreAllMocks()
})

it.each(['refused', 'aborted'] as const)('only a proven %s outcome permits legacy fallback', outcome => {
  const entry = prepared({ outcome })
  expect(legacySubmissionPolicy.uncertain(entry)).toBe(false)
  expect(legacySubmissionPolicy.uncertain({ ...entry, earlierUnknown: true })).toBe(true)
  expect(legacySubmissionPolicy.uncertain({ ...entry, outcome: undefined })).toBe(true)
  expect(legacySubmissionPolicy.uncertain({ ...entry, outcome: 'unknown' })).toBe(true)
  expect(legacySubmissionPolicy.uncertain(undefined)).toBe(false)
})

it('only answers that admitted nothing are definite refusals', () => {
  const gateway = (code: number, reason?: string) => new JsonRpcGatewayError('refused', { code, data: reason ? { reason } : undefined })

  expect(isDefiniteSubmitRefusal(gateway(4009))).toBe(true)
  expect(isDefiniteSubmitRefusal(gateway(4090, 'SESSION_NOT_OWNED'))).toBe(true)
  expect(isDefiniteSubmitRefusal(gateway(4090, 'SESSION_OWNER_UNCONFIRMED'))).toBe(false)
  expect(isDefiniteSubmitRefusal(gateway(4094))).toBe(true)
  expect(isDefiniteSubmitRefusal(new Error('session not found'))).toBe(true)
  expect(isDefiniteSubmitRefusal(new Error('request timed out: prompt.submit'))).toBe(false)
  expect(isDefiniteSubmitRefusal(new Error('socket closed before acknowledgement'))).toBe(false)
})

it('falls back identityless only on a pre-admission refusal of a send with no unknown earlier attempt', async () => {
  const send = vi.fn(async () => 'identityless')
  const base = { admittedReceipt: 'admitted', preAdmission: true, uncertain: false }

  await expect(legacySubmissionPolicy.fallback(new Error('x'), base, send)).resolves.toBe('identityless')
  expect(send).toHaveBeenCalledTimes(1)

  const timeout = new Error('timeout')
  await expect(legacySubmissionPolicy.fallback(timeout, { ...base, preAdmission: false }, send)).rejects.toBe(timeout)
  await expect(legacySubmissionPolicy.fallback(timeout, { ...base, legacyAttempted: true }, send)).rejects.toBe(timeout)
  await expect(legacySubmissionPolicy.fallback(timeout, { ...base, uncertain: true }, send)).rejects.toBeInstanceOf(LegacySendUnconfirmed)

  const conflict = new JsonRpcGatewayError('conflict', { code: 4000, data: { reason: 'admission_conflict', field: 'request_id' } })
  await expect(legacySubmissionPolicy.fallback(conflict, { ...base, uncertain: true }, send)).resolves.toBe('admitted')
  expect(send).toHaveBeenCalledTimes(1)
})

it('a replay after an unanswered attempt is uncertain; one after a definite refusal is not', async () => {
  const onReplay = vi.fn()
  const answers = [new Error('request timed out'), new JsonRpcGatewayError('busy', { code: 4009 }), 'ok']

  const run = legacySubmissionPolicy.noteUnansweredReplays(async () => {
    const next = answers.shift()

    if (next instanceof Error) { throw next }

    return next
  }, onReplay)

  await expect(run()).rejects.toThrow('timed out')
  expect(onReplay).not.toHaveBeenCalled()
  await expect(run()).rejects.toThrow('busy')
  expect(onReplay).toHaveBeenCalledTimes(1)
  await expect(run()).resolves.toBe('ok')
  expect(onReplay).toHaveBeenCalledTimes(2)
})

it('journals each attempt as unknown until it ends, and never downgrades an earlier unknown', async () => {
  const entry = prepared()
  await legacySubmissionPolicy.begin('key', entry)
  expect((await readPreparedSubmission('key'))?.outcome).toBeUndefined()

  await legacySubmissionPolicy.failed('key', entry, new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } }), false)
  expect((await readPreparedSubmission('key'))?.outcome).toBe('refused')

  // A refused attempt that follows an unanswered replay is unknown.
  await legacySubmissionPolicy.begin('key', entry)
  await legacySubmissionPolicy.failed('key', entry, new JsonRpcGatewayError('not owned', { code: 4090 }), true)
  expect((await readPreparedSubmission('key'))?.outcome).toBe('unknown')

  // Once unknown, a later refusal cannot erase it.
  await legacySubmissionPolicy.begin('key', entry)
  expect((await readPreparedSubmission('key'))?.earlierUnknown).toBe(true)
  await legacySubmissionPolicy.failed('key', entry, new JsonRpcGatewayError('busy', { code: 4009 }), false)
  expect((await readPreparedSubmission('key'))).toMatchObject({ outcome: 'unknown', earlierUnknown: true })
})

it('preserves the prepared identity if persisting the queue halt fails', async () => {
  const entry = prepared()
  await writePreparedSubmission('prepared', entry)
  enqueueQueuedPrompt('stored', { id: entry.id, text: entry.text, attachments: [] })
  const storage = pageStorage()
  const setItem = storage.setItem

  vi.spyOn(storage, 'setItem').mockImplementation(function (this: Storage, key, value) {
    if (key === 'hermes.desktop.composerQueue.v1') { throw new Error('ENOSPC') }
    setItem.call(this, key, value)
  })
  await expect(legacySubmissionPolicy.retire('prepared', entry, 'stored', 'Prompt failed')).rejects.toThrow('Could not persist')
  expect(await readPreparedSubmission('prepared')).toEqual(entry)
  expect($parkedQueueSessions.get().stored).toBe(true)
})

it('preserves the prepared identity if a required queue halt finds no exact entry', async () => {
  const entry = prepared({ id: 'missing-input' })
  await writePreparedSubmission('missing-prepared', entry)
  await expect(legacySubmissionPolicy.retire('missing-prepared', entry, 'wrong-key', 'Prompt failed', true)).rejects.toThrow('Could not locate')
  expect(await readPreparedSubmission('missing-prepared')).toEqual(entry)
})

it('clears legacyAttempted on definite refusals and keeps it on uncertain failures', async () => {
  const gateway = (code: number, reason?: string) => new JsonRpcGatewayError('refused', { code, data: reason ? { reason } : undefined })

  for (const refusal of [
    gateway(4090, 'SESSION_NOT_OWNED'),
    gateway(4009),
    gateway(4094),
    new Error('session not found')
  ]) {
    const entry = prepared({ id: `definite-${refusal.message}` })
    await expect(
      legacySubmissionPolicy.sendIdentityless('definite-key', entry, { text: 'resume', submission_id: entry.id }, async () => {
        throw refusal
      })
    ).rejects.toBe(refusal)
    expect(entry.legacyAttempted).toBe(false)
    expect((await readPreparedSubmission('definite-key'))?.legacyAttempted).toBe(false)
  }

  for (const uncertain of [
    gateway(4090, 'SESSION_OWNER_UNCONFIRMED'),
    new Error('request timed out: prompt.submit')
  ]) {
    const entry = prepared({ id: `uncertain-${uncertain.message}` })
    await expect(
      legacySubmissionPolicy.sendIdentityless('uncertain-key', entry, { text: 'resume', submission_id: entry.id }, async () => {
        throw uncertain
      })
    ).rejects.toBe(uncertain)
    expect(entry.legacyAttempted).toBe(true)
    expect((await readPreparedSubmission('uncertain-key'))?.legacyAttempted).toBe(true)
  }
})

it('warns and rethrows the original refusal when persisting cleared legacyAttempted fails', async () => {
  const entry = prepared({ id: 'storage-fail' })
  const refusal = new JsonRpcGatewayError('not owned', { code: 4090, data: { reason: 'SESSION_NOT_OWNED' } })
  const storage = pageStorage()
  const setItem = storage.setItem
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
  let writes = 0

  vi.spyOn(storage, 'setItem').mockImplementation(function (this: Storage, key, value) {
    writes += 1
    if (writes > 1) { throw new Error('ENOSPC') }
    setItem.call(this, key, value)
  })

  await expect(
    legacySubmissionPolicy.sendIdentityless('storage-key', entry, { text: 'resume', submission_id: entry.id }, async () => {
      throw refusal
    })
  ).rejects.toBe(refusal)
  expect(entry.legacyAttempted).toBe(false)
  expect(warn).toHaveBeenCalledTimes(1)
})

it('treats pre-fix refused legacyAttempted records as safe unless earlierUnknown is set, and prunes only expired safe entries', async () => {
  expect(isLegacyUnconfirmed(prepared({ legacyAttempted: true, outcome: 'refused', earlierUnknown: false }))).toBe(false)
  expect(isLegacyUnconfirmed(prepared({ legacyAttempted: true, outcome: 'refused', earlierUnknown: true }))).toBe(true)
  expect(isLegacyUnconfirmed(prepared({ legacyAttempted: true, outcome: 'unknown' }))).toBe(true)
  expect(isLegacyUnconfirmed(prepared({ legacyAttempted: true }))).toBe(true)

  const expiredAt = Date.now() - PREPARED_SUBMISSION_TTL_MS - 1_000
  const staleSafe = prepared({ id: 'stale-safe', outcome: 'refused', updatedAt: expiredAt })
  const staleUncertain = prepared({ id: 'stale-uncertain', outcome: 'unknown', updatedAt: expiredAt })
  const staleNoTimestamp = prepared({ id: 'stale-no-ts', outcome: 'refused' })
  const fresh = prepared({ id: 'fresh-entry', outcome: 'refused', updatedAt: Date.now() })

  await writePreparedSubmission('stale-safe-key', staleSafe)
  await writePreparedSubmission('stale-uncertain-key', staleUncertain)
  await writePreparedSubmission('stale-no-ts-key', staleNoTimestamp)
  await writePreparedSubmission('fresh-key', fresh)

  expect(await readPreparedSubmission('stale-safe-key')).toBeUndefined()
  expect(await readPreparedSubmission('stale-uncertain-key')).toEqual(staleUncertain)
  expect(await readPreparedSubmission('stale-no-ts-key')).toEqual(staleNoTimestamp)
  expect(await readPreparedSubmission('fresh-key')).toEqual(fresh)

  const entry = prepared({ id: 'stamped' })
  await legacySubmissionPolicy.begin('stamped-key', entry)
  expect(typeof entry.updatedAt).toBe('number')
})
