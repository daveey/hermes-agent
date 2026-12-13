import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createApiTiming } from './api-timing.ts'

test('preload waits for settlement, preserves results and errors, and isolates observers', async () => {
  let now = 100
  const timing = createApiTiming(() => now)
  const events = []
  const stop = timing.subscribe((...event) => events.push(event))
  let resolve
  const pending = timing.run({ path: '/api/status' }, () => new Promise(done => { resolve = done }))
  now = 1100
  assert.deepEqual(events, [])
  resolve('decoded')
  assert.equal(await pending, 'decoded')
  assert.deepEqual(events, [['/api/status', 'GET', 1]])
  const error = new Error('transport failure')
  await assert.rejects(timing.run({ path: '/api/status', method: 'POST' }, async () => { throw error }), e => e === error)
  assert.equal(events.length, 2)
  stop()
  await timing.run({ path: '/api/status' }, async () => {})
  assert.equal(events.length, 2)
  timing.subscribe(() => { throw Error('broken observer') })
  assert.equal(await timing.run({ path: '/api/status' }, async () => 7), 7)
  await assert.rejects(timing.run({ path: '/api/status' }, async () => { throw error }), e => e === error)
})
