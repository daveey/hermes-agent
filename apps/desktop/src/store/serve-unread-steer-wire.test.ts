import { beforeEach, expect, it } from 'vitest'

import { $queuedPromptsBySession, getQueuedPrompts } from './composer-queue'
import { readPendingSubmissions, reconcilePendingSubmissions } from './pending-submissions'
import wire from './serve-unread-steer-wire.json'

beforeEach(() => {
  window.localStorage.clear()
  $queuedPromptsBySession.set({})
})

// The Python public-handler/finalizer test asserts exact equality with this fixture.
it('repaints the unread serve correction from actual producer frames', () => {
  for (const rows of wire) {
    reconcilePendingSubmissions('chat', rows)
  }

  expect(getQueuedPrompts('chat').map(({ id, text, serverStatus }) => ({ id, text, serverStatus })))
    .toEqual([{ id: 'correction', text: 'unread correction', serverStatus: 'queued' }])
  expect(readPendingSubmissions('chat').correction.status).toBe('queued')
})

it('retires a consumed serve correction without requeueing the original turn', () => {
  for (const rows of [...wire.slice(0, -1), []]) {
    reconcilePendingSubmissions('chat', rows)
  }

  expect(getQueuedPrompts('chat')).toEqual([])
})
