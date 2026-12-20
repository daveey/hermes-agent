import assert from 'node:assert/strict'
import { test } from 'node:test'
import { withRpcPhases, withRpcTransport, rpcPhaseTimer, rpcTransportTimer } from './rpc-phases.ts'

test('request-local phases isolate overlapping calls, report once, and cannot alter failures', async () => {
  let now = 0
  const a = [], b = []
  let release
  const pending = withRpcPhases((...event) => a.push(event), async () => {
    const stop = rpcPhaseTimer('admission')
    await new Promise(done => { release = done })
    stop(); stop()
    return withRpcTransport(true, async () => {
      const end = rpcTransportTimer()
      now += 30
      end()
      return 7
    })
  }, () => now)
  withRpcPhases((...event) => b.push(event), () => {
    const stop = rpcTransportTimer()
    now += 20
    stop()
  }, () => now)
  now += 80
  release()
  assert.equal(await pending, 7)
  assert.deepEqual(a, [['admission', 0.1], ['ssh_transport', 0.03]])
  assert.deepEqual(b, [['http_transport', 0.02]])
  const failure = new Error('original')
  await assert.rejects(withRpcPhases(() => { throw Error('observer') }, async () => {
    const stop = rpcPhaseTimer('response_decode')
    try { throw failure } finally { stop() }
  }), error => error === failure)
  rpcPhaseTimer('admission')()
})
