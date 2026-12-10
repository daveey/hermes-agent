import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createRum } from './rum.ts'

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
