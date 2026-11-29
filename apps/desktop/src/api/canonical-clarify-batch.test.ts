// @vitest-environment node
import { expect, test } from 'vitest'

import { HermesGateway } from './client'

// The owner asks a multi-question clarify as ONE request (the card's single form) only for a turn
// whose submit declared `clarify_batch`; an older owner's closed submit params refuse the key, so the
// Desktop declares it only where `client.capabilities` advertised `canonical_clarify_batch`.
async function submitThrough(
  capabilities: Record<string, unknown> | null,
  dial = 'native_dial=fixture&ticket=t',
  extra: Record<string, unknown> = {}
) {
  const wsPackage = 'ws'
  const { WebSocketServer } = await import(wsPackage)
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 })
  await new Promise<void>(resolve => server.once('listening', resolve))
  const submits: Record<string, unknown>[] = []
  let advertised = 0

  server.on('connection', (socket: any) => {
    socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready', payload: {} } }))
    socket.on('message', (bytes: Buffer) => {
      const frame = JSON.parse(bytes.toString())
      const reply = (result: unknown) => socket.send(JSON.stringify({ jsonrpc: '2.0', id: frame.id, result }))

      if (frame.method === 'client.capabilities') {
        if (frame.params.server_requests) {
          advertised++
        }

        return capabilities
          ? reply({ server_requests: ['clarify'], ...capabilities })
          : socket.send(
              JSON.stringify({ jsonrpc: '2.0', id: frame.id, error: { code: -32601, message: 'unknown method' } })
            )
      }

      if (frame.method === 'session.resume') {
        return reply({
          session_id: 's',
          revision: 1,
          execution_generation: 1,
          replay_epoch: 'e',
          last_sequence: 0,
          prompts: []
        })
      }

      if (frame.method === 'prompt.submit') {
        submits.push(frame.params)
      }

      reply({
        admission_id: `a${submits.length}`,
        ref: { session_id: 's' },
        sequence: 1,
        status: 'queued',
        outcome: null,
        authority_epoch: 1,
        execution_generation: 1
      })
    })
  })
  const client = new HermesGateway()

  try {
    await client.connect(`ws://127.0.0.1:${(server.address() as { port: number }).port}/api/ws?${dial}`)
    await expect.poll(() => advertised).toBe(1)
    // Let the capability answer land before the turn, as the app's boot does.
    await new Promise(resolve => setTimeout(resolve, 20))
    await client.request('prompt.submit', { session_id: 's', text: 'one', ...extra })
    await client.request('prompt.submit', { session_id: 's', text: 'two', ...extra })

    return submits
  } finally {
    client.close()

    for (const socket of server.clients) {
      socket.terminate()
    }

    await new Promise<void>(resolve => server.close(() => resolve()))
  }
}

test('optional trace identifiers reach only a capable canonical owner', async () => {
  const ids = { trace_id: 'a'.repeat(32), root_span_id: 'b'.repeat(16) }
  const capable = await submitThrough({ canonical_turn_latency: true }, undefined, { latency_trace: ids })
  expect(capable.map(p => p.latency_trace)).toEqual([ids, ids])

  for (const caps of [{}, null]) {
    const old = await submitThrough(caps, undefined, { latency_trace: ids })
    expect(old).toHaveLength(2)
    expect(old.every(p => !('latency_trace' in p))).toBe(true)
  }
})

test('legacy connections retain traces only with an advertised turn capability', async () => {
  const ids = { trace_id: 'a'.repeat(32), root_span_id: 'b'.repeat(16) }

  for (const caps of [{ turn_latency: true }, { turn_latency: true, canonical_turn_latency: true }]) {
    const submits = await submitThrough(caps, '', { latency_trace: ids })
    expect(submits.map(p => p.latency_trace)).toEqual([ids, ids])
  }

  // Previous legacy backends advertise canonical-only support but reject the trace param.
  for (const caps of [
    {},
    null,
    { canonical_turn_latency: true },
    { turn_latency: false, canonical_turn_latency: true },
    { turn_latency: 'true' }
  ]) {
    const submits = await submitThrough(caps, '', { latency_trace: ids })
    expect(submits).toHaveLength(2)
    expect(submits.every(p => !('latency_trace' in p))).toBe(true)
  }
})

test('every turn declares clarify_batch to an owner advertising canonical_clarify_batch', async () => {
  const submits = await submitThrough({ declines_not_shown: true, canonical_clarify_batch: true })
  expect(submits.map(params => params.clarify_batch)).toEqual([true, true])
})

test('an older owner (no field, or no client.capabilities at all) never sees the key', async () => {
  for (const capabilities of [{ declines_not_shown: true }, null]) {
    const submits = await submitThrough(capabilities)
    expect(submits).toHaveLength(2)
    expect(submits.some(params => 'clarify_batch' in params)).toBe(false)
  }
})
