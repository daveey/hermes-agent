import { afterEach, expect, it, vi } from 'vitest'

import { $resumeReattachSessionId, setResumeReattachSessionId } from '@/store/session'

import { $resumeReconnect } from './resume-latches'
import { RESUME_STALL_MS, trackResumeSession } from './tracked-resume'

function pendingResume() {
  let resolve!: () => void

  const resume = vi.fn(
    () =>
      new Promise<void>(done => {
        resolve = done
      })
  )

  return { resume, finish: () => resolve() }
}

afterEach(() => {
  vi.useRealTimers()
  $resumeReconnect.set(null)
  setResumeReattachSessionId(null)
})

it('does not report a stall for an attempt superseded by navigation', async () => {
  vi.useFakeTimers()
  let current = true
  const flight = pendingResume()
  const pending = trackResumeSession(flight.resume, () => () => current)('stored-1')
  current = false
  await vi.advanceTimersByTimeAsync(RESUME_STALL_MS)
  expect($resumeReconnect.get()).toBeNull()
  flight.finish()
  await pending
})

it('a late completion cannot dismiss a newer retry incident', async () => {
  vi.useFakeTimers()
  const flight = pendingResume()
  const pending = trackResumeSession(flight.resume, () => () => true)('stored-1')
  await vi.advanceTimersByTimeAsync(RESUME_STALL_MS)
  expect($resumeReconnect.get()?.sessionId).toBe('stored-1')
  const newer = { sessionId: 'stored-1', attempt: 1, attempting: true, retryAt: null }
  $resumeReconnect.set(newer)
  flight.finish()
  await pending
  expect($resumeReconnect.get()).toBe(newer)
})

it('retires a stall reattach latch when a delayed permanent/read-only fallback finishes', async () => {
  vi.useFakeTimers()
  const flight = pendingResume()
  const pending = trackResumeSession(flight.resume, () => () => true)('stored-1')
  await vi.advanceTimersByTimeAsync(RESUME_STALL_MS)
  expect($resumeReattachSessionId.get()).toBe('stored-1')
  flight.finish()
  await pending
  expect($resumeReconnect.get()).toBeNull()
  expect($resumeReattachSessionId.get()).toBeNull()
})

it.each([400, 401, 403, 404, 4132])('preserves permanent refusal %s without a later stall notice', async code => {
  vi.useFakeTimers()
  const error = Object.assign(new Error('earlier timeout'), { code })

  const tracked = trackResumeSession(
    async (_id: string) => {
      throw error
    },
    () => () => true
  )

  await expect(tracked('stored-1')).rejects.toBe(error)
  await vi.advanceTimersByTimeAsync(RESUME_STALL_MS * 2)
  expect($resumeReconnect.get()).toBeNull()
})
