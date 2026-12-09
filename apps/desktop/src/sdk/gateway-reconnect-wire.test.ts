// @vitest-environment node
import { afterEach, expect, it, vi } from 'vitest'

import { HermesGateway } from '@/api/client'

import { requestWithGatewayReconnect } from './gateway-reconnect'

const wsPackage = 'ws'
const { WebSocket: NodeWebSocket, WebSocketServer } = await import(wsPackage)
const cleanup: Array<() => Promise<void>> = []

afterEach(async () => {
  for (const close of cleanup.splice(0).reverse()) { await close() }
  vi.unstubAllGlobals()
})

async function fixture(rejectHandshake: (attempt: number) => number | undefined) {
  let handshakes = 0
  const frames: Array<{ id: number; method: string; params: Record<string, unknown> }> = []

  const server = new WebSocketServer({
    host: '127.0.0.1', port: 0,
    verifyClient: (_info: unknown, done: (ok: boolean, code?: number) => void) => {
      const status = rejectHandshake(++handshakes)
      done(status === undefined, status)
    }
  })

  cleanup.push(async () => {
    for (const socket of server.clients) { socket.terminate() }
    await new Promise<void>(resolve => server.close(() => resolve()))
  })
  await new Promise<void>(resolve => server.once('listening', resolve))
  const gateway = new HermesGateway()
  cleanup.push(async () => { gateway.close() })
  const address = server.address() as { port: number }
  const url = `ws://127.0.0.1:${address.port}/api/ws`

  server.on('connection', (socket: any) => {
    socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready', payload: {} } }))
    socket.on('message', (bytes: Buffer) => {
      const frame = JSON.parse(bytes.toString())

      if (frame.method === 'prompt.submit' || frame.method === 'session.resume') { frames.push(frame) }

      if (frame.method === 'prompt.submit' && frames.filter(value => value.method === 'prompt.submit').length === 1) {
        // The server admitted this identity, but its ACK was lost. The next dial can also fail.
        socket.terminate()
      } else {
        socket.send(JSON.stringify({ jsonrpc: '2.0', id: frame.id, result: 'accepted' }))
      }
    })
  })

  const request = vi.fn(async (params: Record<string, unknown>, timeoutMs?: number, signal?: AbortSignal) => {
    await gateway.connect(url)
    signal?.throwIfAborted()

    return gateway.request('submission_id' in params ? 'prompt.submit' : 'session.resume', params, timeoutMs, signal)
  })

  return { gateway, url, request, frames, handshakes: () => handshakes }
}

it('recovers a real first-dial HTTP 503 with the renderer-compatible opaque error event', async () => {
  const f = await fixture(attempt => attempt === 1 ? 503 : undefined)
  await expect(requestWithGatewayReconnect('session.resume', { profile: 'worker' }, undefined,
    { waitForReconnect: true, retryBudgetMs: 2_000 }, f.request)).resolves.toBe('accepted')
  expect(f.handshakes()).toBe(2)
  expect(f.frames).toHaveLength(1)
})

it('keeps the same wire submission_id across a lost ACK followed by a real failed redial', async () => {
  vi.stubGlobal('WebSocket', NodeWebSocket)
  const f = await fixture(attempt => attempt === 2 ? 503 : undefined)
  await expect(requestWithGatewayReconnect('prompt.submit', { session_id: 's', text: 'hello', profile: 'worker' }, undefined,
    { waitForReconnect: true, retryBudgetMs: 2_000 }, f.request)).resolves.toBe('accepted')
  expect(f.handshakes()).toBe(3)
  const submissions = f.frames.filter(frame => frame.method === 'prompt.submit')
  expect(submissions).toHaveLength(2)
  expect(submissions[0]!.params.submission_id).toEqual(expect.any(String))
  expect(submissions[1]!.params).toEqual(submissions[0]!.params)
})

it.each([
  [400, false], [401, false], [403, false], [404, false], [429, false],
  [401, true], [403, true]
] as const)('preserves terminal HTTP %s through a concurrent primary request (native=%s)', async (status, native) => {
  vi.stubGlobal('WebSocket', NodeWebSocket)
  const f = await fixture(() => status)
  // Unlike a secondary pool adapter, the primary request does not await connect().
  const connecting = f.gateway.connect(native ? `${f.url}?native_dial=browser&ticket=fixture` : f.url).catch(error => error)

  const request = vi.fn((params: Record<string, unknown>, timeout?: number, signal?: AbortSignal) =>
    f.gateway.request('session.resume', params, timeout, signal))

  const waiting = requestWithGatewayReconnect('session.resume', {}, undefined,
    { waitForReconnect: true, retryBudgetMs: 1_000 }, request)

  const refusal = await connecting
  await expect(waiting).rejects.toBe(refusal)
  expect(refusal.retryable).toBe(false)
  expect(request).toHaveBeenCalledOnce()
  // Requests arriving after the failed dial must retain its terminal verdict too.
  await expect(f.gateway.request('session.resume')).rejects.toBe(refusal)
  expect(f.handshakes()).toBe(1)
  expect(f.frames).toHaveLength(0)
})

it('recovers a concurrent primary request after a transient HTTP 503 and owner redial', async () => {
  vi.stubGlobal('WebSocket', NodeWebSocket)
  const f = await fixture(attempt => attempt === 1 ? 503 : undefined)
  const connecting = f.gateway.connect(f.url).catch(error => error)

  const request = vi.fn((params: Record<string, unknown>, timeout?: number, signal?: AbortSignal) =>
    f.gateway.request('session.resume', params, timeout, signal))

  const waiting = requestWithGatewayReconnect('session.resume', {}, undefined,
    { waitForReconnect: true, retryBudgetMs: 2_000 }, request)

  expect((await connecting).retryable).toBe(true)
  // Reconnection belongs to the existing connection owner, not the plugin helper.
  await f.gateway.connect(f.url)
  await expect(waiting).resolves.toBe('accepted')
  expect(request).toHaveBeenCalledTimes(2)
  expect(f.handshakes()).toBe(2)
  expect(f.frames).toHaveLength(1)
})

it.each([400, 401, 403, 404, 429])('does not redial an observable HTTP %s handshake refusal', async status => {
  // `ws` exposes the HTTP status on its ErrorEvent; browser WebSocket intentionally hides it.
  vi.stubGlobal('WebSocket', NodeWebSocket)
  const f = await fixture(() => status)
  await expect(requestWithGatewayReconnect('session.resume', {}, undefined,
    { waitForReconnect: true, retryBudgetMs: 2_000 }, f.request)).rejects.toThrow('Could not connect')
  expect(f.handshakes()).toBe(1)
  expect(f.request).toHaveBeenCalledOnce()
  expect(f.frames).toHaveLength(0)
})
