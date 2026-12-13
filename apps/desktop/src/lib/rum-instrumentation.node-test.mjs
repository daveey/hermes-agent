import './rum-test-loader.mjs'
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { registerHooks } from 'node:module'
const { createRum, desktopRum, noteDesktopReady, setRumSender } = await import('./rum.ts')

// Match the bundler's extensionless TS resolution for this dependency-free test.
registerHooks({ resolve(specifier, context, next) {
  return next(specifier === './rum' ? './rum.ts' : specifier, context)
} })
const { fetchAuroraState, subscribeAuroraState } = await import('./aurora-state.ts')

test('RPC timing waits for settlement; results/errors are preserved and only RPC timeouts classified', async () => {
  const events = []
  let now = 0
  const rum = createRum(async batch => events.push(...batch), () => now)
  let resolve
  const pending = rum.request('prompt.submit', () => new Promise(done => { resolve = done }))
  now = 1500
  await rum.flush()
  assert.deepEqual(events, [])
  resolve('accepted')
  assert.equal(await pending, 'accepted')
  await rum.flush()
  assert.deepEqual(events, [{ type: 'action', action: 'prompt_submit', duration_seconds: 1.5 }])
  events.length = 0
  for (const message of ['request timed out after 30s: session.resume', 'Hermes gateway request timed out', 'AbortError', 'server said timed out']) {
    const error = new Error(message)
    await assert.rejects(rum.request('session.resume', async () => { throw error }), value => value === error)
  }
  await rum.flush()
  assert.deepEqual(events, Array(2).fill({ type: 'ui_error', kind: 'rpc_timeout' }))
})

test('first ready is recorded once; Aurora load includes body decode, not just dispatch', async () => {
  const events = []
  setRumSender(async batch => events.push(...batch))
  noteDesktopReady()
  noteDesktopReady()
  await desktopRum.flush()
  assert.equal(events.length, 1)
  assert.equal(events[0].action, 'cold_boot')
  assert.ok(events[0].duration_seconds >= 0)
  events.length = 0
  let decode
  const pending = fetchAuroraState({ baseUrl: 'https://private.example', fetchImpl: async () => ({ ok: true, json: () => new Promise(resolve => { decode = resolve }) }) })
  await Promise.resolve()
  await desktopRum.flush()
  assert.deepEqual(events, [])
  decode({ cursor: 5, open_cards: [] })
  assert.equal((await pending).version, 5)
  await desktopRum.flush()
  assert.equal(events.length, 1)
  assert.equal(events[0].action, 'board_load')
  assert.ok(!JSON.stringify(events).includes('private'))
})

for (const reason of ['http_error', 'missing_body', 'eof', 'transport_error', 'abort']) {
  test(`Aurora reconnect classifies ${reason}; unsubscribe is not a reconnect`, async () => {
    const events = []
    setRumSender(async batch => events.push(...batch))
    let unsubscribe
    let observed
    const fetched = new Promise(resolve => { observed = resolve })
    let calls = 0
    unsubscribe = subscribeAuroraState({
      baseUrl: 'https://secret.example',
      fetchImpl: async () => {
        calls++
        observed()
        if (calls > 1) return new Promise(() => {})
        if (reason === 'abort') {
          queueMicrotask(() => unsubscribe())
          throw new Error('aborted secret')
        }
        if (reason === 'transport_error') throw new Error('secret transport details')
        if (reason === 'http_error') return new Response(null, { status: 503 })
        if (reason === 'missing_body') return new Response(null)
        return new Response(new ReadableStream({ start(controller) { controller.close() } }))
      }
    }, () => {}, undefined, 1)
    await fetched
    await new Promise(resolve => setTimeout(resolve, 0))
    unsubscribe()
    await desktopRum.flush()
    assert.deepEqual(events, reason === 'abort' ? [] : [{ type: 'sse_reconnect', reason }])
  })
}
