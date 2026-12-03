import { expect, it, vi } from 'vitest'

import { legacySubmissionPolicy } from './legacy-submission-policy'
import type { PreparedSubmission } from './prepared-submissions'

it('must not erase an unknown retained outcome when the pre-begin journal read fails and this retry aborts', async () => {
  const entry: PreparedSubmission = { id: 'unknown-old-build', owner: null, attachments: [], text: 'maybe admitted', params: {} }
  let saved: PreparedSubmission = { ...entry }
  const original = window.hermesDesktop
  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: {
    preparedSubmissions: {
      read: vi.fn(async () => { throw new Error('transient native read failure') }),
      update: vi.fn(async (_key: string, value: string) => { saved = JSON.parse(value) })
    }
  } })

  try {
    expect(legacySubmissionPolicy.uncertain(entry)).toBe(true)
    await legacySubmissionPolicy.begin('review-key', entry, legacySubmissionPolicy.uncertain(entry))
    await legacySubmissionPolicy.aborted('review-key', entry)
    console.log('saved after aborted retry:', saved)
    expect(legacySubmissionPolicy.uncertain(saved)).toBe(true)
  } finally {
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: original })
  }
})
