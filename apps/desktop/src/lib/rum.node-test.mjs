import './rum-test-loader.mjs'
import assert from 'node:assert/strict'
import { test } from 'node:test'
const { createRum } = await import('./rum.ts')

test('bounded batches, enum validation and finite duration bounds', async () => {
  const batches = []
  const rum = createRum(async events => batches.push(events))
  rum.action('private session text', 1)
  for (const value of [NaN, Infinity, -1, 3601]) rum.action('cold_boot', value)
  rum.error('private error text')
  rum.reconnect('https://private.host')
  for (let i = 0; i < 101; i++) rum.error('rpc_timeout')
  await rum.flush()
  assert.equal(batches.length, 1)
  assert.equal(batches[0].length, 100)
  assert.deepEqual(batches[0][0], { type: 'ui_error', kind: 'rpc_timeout' })
  await rum.flush()
  assert.equal(batches.length, 1)
})

test('silent failure is never retried; timing finishes only once', async () => {
  let calls = 0
  let now = 100
  const rum = createRum(async events => {
    calls++
    assert.deepEqual(events, [{ type: 'action', action: 'session_switch', duration_seconds: 3 }])
    throw Error('offline')
  }, () => now)
  const finish = rum.time('session_switch')
  now = 3100
  finish()
  finish()
  await rum.flush()
  await rum.flush()
  assert.equal(calls, 1)
})

test('hung delivery allows no concurrent delivery or unbounded backlog', async () => {
  let release
  let calls = 0
  const rum = createRum(() => { calls++; return new Promise(resolve => { release = resolve }) })
  rum.reconnect('eof')
  const pending = rum.flush()
  rum.error('ssh_drop')
  await rum.flush()
  assert.equal(calls, 1)
  release()
  await pending
  await rum.flush()
  assert.equal(calls, 1)
})

test('HTTP timing includes delayed settlement, strips PII, counts failures and excludes delivery', async () => {
  const events = []
  let now = 100
  const rum = createRum(async batch => events.push(...batch), () => now)
  let resolve
  const pending = rum.http('/api/sessions/private@example.com/messages?token=secret', 'get',
    () => new Promise(done => { resolve = done }))
  now = 1100
  await rum.flush()
  assert.deepEqual(events, [])
  resolve('decoded body')
  assert.equal(await pending, 'decoded body')
  const error = new Error('private exception')
  await assert.rejects(rum.http('/api/plugins/browser-focus/live/frame?private', 'private', async () => {
    now = 2100
    throw error
  }), e => e === error)
  await rum.http('/api/metrics/rum?token=private', 'POST', async () => {})
  for (const duration of [-1, NaN, Infinity, 3601]) rum.rpc('/api/status', 'GET', duration)
  rum.action('lane_deck_load', 0.5)
  rum.action('session_panel_load', 0.25)
  await rum.flush()
  assert.deepEqual(events, [
    { type: 'rpc', route: '/api/sessions/{session_id}/messages', method: 'GET', duration_seconds: 1 },
    { type: 'rpc', route: '/api/plugins/browser-focus/live/frame', method: 'OTHER', duration_seconds: 1 },
    { type: 'action', action: 'lane_deck_load', duration_seconds: 0.5 },
    { type: 'action', action: 'session_panel_load', duration_seconds: 0.25 }
  ])
})
